"""Ночная мутационная проверка (#1040, spec 0092): ловят ли тесты поломку свежих строк.

Каждую ночь job `mutation` (`.github/workflows/mutation.yml`) портит по одному месту
в строках, изменённых в `main` за сутки, в областях `AREAS`, и смотрит, покраснеют ли
тесты. Мутантов порождает cosmic-ray: `init`, фильтры `cr-filter-git` (только изменённые
строки) и `cr-filter-operators` (`EXCLUDED_OPERATORS`); файл портит его `apply`. Тесты
этот модуль гоняет сам, в два этапа: сначала тесты области, выживший — полным набором.
Так «выжил» значит «весь набор зелёный на испорченной строке», а таймаут считается
отдельно: cosmic-ray записал бы его в «убит» (`cosmic_ray/testing.py`, 8.9).

Итог — `report.md` и `results.json` в каталоге `--out` (`mutation_report.py`).
Проверка не обязательная: код 1 — только когда сломан сам прогон (git, cosmic-ray).
"""

from __future__ import annotations

import argparse
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from itertools import chain, zip_longest
from pathlib import Path

from hospitality.tools.mutation_areas import AREAS, EXCLUDED_OPERATORS, Area
from hospitality.tools.mutation_report import Mutant, Outcome, Verdict, write_report

_ROOT = Path(__file__).resolve().parents[3]


# Таймаут прогона — от замера того же набора на неиспорченном коде.
TIMEOUT_FACTOR = 2.0
TIMEOUT_SLACK_SECONDS = 60.0
# Бюджет цикла: job ограничен 330 минутами, после цикла остаётся отчёт.
DEFAULT_BUDGET_MINUTES = 300.0

_PYTEST = (sys.executable, "-m", "pytest", "-x", "-q", "--no-cov", "-p", "no:cacheprovider")
_PENDING_SQL = (
    "SELECT m.job_id, m.module_path, m.operator_name, m.occurrence, m.start_pos_row "
    "FROM mutation_specs AS m LEFT JOIN work_results AS r ON r.job_id = m.job_id "
    "WHERE r.job_id IS NULL "
    "ORDER BY m.module_path, m.start_pos_row, m.operator_name, m.occurrence"
)


class RunError(RuntimeError):
    """Сломан сам прогон: git, cosmic-ray или шаблоны областей."""


@dataclass(frozen=True)
class Done:
    returncode: int
    output: str
    timed_out: bool = False


# Команда, таймаут в секундах (None — без срока) → итог.
Runner = Callable[[Sequence[str], float | None], Done]


def run_command(command: Sequence[str], timeout: float | None) -> Done:
    """Команда в своей группе процессов: таймаут убивает и воркеры pytest-xdist."""
    # Без байткода: испорченный и восстановленный файл в одну секунду и одного размера
    # иначе прочитался бы из устаревшего .pyc.
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen(
        list(command),
        cwd=_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return Done(returncode=-1, output=out or "", timed_out=True)
    return Done(returncode=proc.returncode, output=out or "")


def area_of(path: str) -> Area | None:
    """Область исходного файла; тесты и не-Python не мутируются."""
    if not path.endswith(".py") or "/tests/" in path:
        return None
    for area in AREAS:
        if any(fnmatchcase(path, pattern) for pattern in area.sources):
            return area
    return None


def plan(paths: Sequence[str]) -> dict[str, list[str]]:
    """Изменённые файлы по областям — в порядке `AREAS`."""
    grouped: dict[str, list[str]] = {area.key: [] for area in AREAS}
    for path in sorted(set(paths)):
        area = area_of(path)
        if area is not None and (_ROOT / path).is_file():
            grouped[area.key].append(path)
    return {key: files for key, files in grouped.items() if files}


def tests_of(area: Area, root: Path = _ROOT) -> list[str]:
    """Тесты области; шаблон без единого файла — ошибка: список устарел."""
    found: list[str] = []
    for pattern in area.tests:
        matches = sorted(str(p.relative_to(root)) for p in root.glob(pattern))
        if not matches:
            raise RunError(f"область «{area.title}»: шаблон тестов {pattern} не нашёл файлов")
        found.extend(m for m in matches if m not in found)
    return found


def _toml_list(values: Sequence[str]) -> str:
    # Строка TOML — в двойных кавычках с экранированием \ и "; пути и имена операторов
    # других спецсимволов не содержат.
    quoted = (v.replace("\\", "\\\\").replace('"', '\\"') for v in values)
    return "[" + ", ".join(f'"{v}"' for v in quoted) + "]"


def render_config(files: Sequence[str], tests: Sequence[str], base: str) -> str:
    """Конфиг cosmic-ray области; test-command — для ручного `cosmic-ray exec`."""
    command = " ".join(("python", *_PYTEST[1:], *tests))
    return "\n".join(
        (
            "[cosmic-ray]",
            f"module-path = {_toml_list(files)}",
            "timeout = 600.0",
            "excluded-modules = []",
            f"test-command = {_toml_list([command])[1:-1]}",
            "",
            "[cosmic-ray.distributor]",
            'name = "local"',
            "",
            "[cosmic-ray.filters.git-filter]",
            f"branch = {_toml_list([base])[1:-1]}",
            "",
            "[cosmic-ray.filters.operators-filter]",
            f"exclude-operators = {_toml_list(EXCLUDED_OPERATORS)}",
            "",
        )
    )


def pending_mutants(session: Path, area: str) -> list[Mutant]:
    """Мутанты сеанса, которые фильтры оставили: у них ещё нет строки результата."""
    with sqlite3.connect(session) as db:
        rows = db.execute(_PENDING_SQL).fetchall()
    return [Mutant(area, str(r[0]), str(r[1]), str(r[2]), int(r[3]), int(r[4])) for r in rows]


def interleave(groups: Sequence[Sequence[Mutant]]) -> list[Mutant]:
    """По одному из каждой области по кругу: бюджет кончится — все области проверены."""
    return [m for m in chain.from_iterable(zip_longest(*groups)) if m is not None]


def _check(runner: Runner, command: Sequence[str]) -> str:
    done = runner(command, None)
    if done.returncode != 0:
        raise RunError(f"{' '.join(command)}: код {done.returncode}\n{done.output[-2000:]}")
    return done.output


def _tool(name: str) -> str:
    # Скрипты cosmic-ray стоят рядом с интерпретатором — в .venv и в Python раннера.
    return str(Path(sys.executable).with_name(name))


def prepare_area(
    area: Area, files: Sequence[str], tests: Sequence[str], base: str, out: Path, runner: Runner
) -> list[Mutant]:
    """Сеанс cosmic-ray области: мутанты в изменённых строках, без исключённых операторов."""
    config = out / f"{area.key}.toml"
    session = out / f"{area.key}.sqlite"
    config.write_text(render_config(files, tests, base), encoding="utf-8")
    _check(runner, (_tool("cosmic-ray"), "init", str(config), str(session)))
    _check(runner, (_tool("cr-filter-git"), "--config", str(config), str(session)))
    _check(runner, (_tool("cr-filter-operators"), str(session), str(config)))
    return pending_mutants(session, area.key)


@dataclass
class Loop:
    """Прогон мутантов в пределах бюджета; замеры наборов — лениво, по первой нужде."""

    runner: Runner
    deadline: float
    area_tests: dict[str, list[str]]
    clock: Callable[[], float] = time.monotonic
    # Процессы pytest-xdist: раннеру — по ядрам, Mac пула — 2, как `make check`.
    workers: str = "auto"
    # Таймаут набора по замеру; None — набор не прошёл на неиспорченном коде.
    timeouts: dict[str, float | None] = field(default_factory=dict)
    # Секунды замера на неиспорченном коде — в results.json для итога пробы.
    baselines: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def _left(self) -> float:
        return self.deadline - self.clock()

    def _measure(self, key: str, command: Sequence[str], title: str) -> float | None:
        if key not in self.timeouts:
            started = self.clock()
            done = self.runner(command, max(self._left(), 1.0))
            if done.timed_out:
                self.timeouts[key] = None
                self.notes.append(f"{title}: замер без поломки не уложился в бюджет")
            elif done.returncode != 0:
                self.timeouts[key] = None
                tail = done.output[-300:].strip()
                self.notes.append(f"{title} красные без поломки — мутанты не проверены: {tail}")
            else:
                spent = self.clock() - started
                self.baselines[key] = round(spent, 1)
                self.timeouts[key] = spent * TIMEOUT_FACTOR + TIMEOUT_SLACK_SECONDS
        return self.timeouts[key]

    def _tests(self, command: Sequence[str], timeout: float, killed: Verdict) -> Verdict:
        left = self._left()
        done = self.runner(command, min(timeout, left))
        if done.timed_out:
            # Срок урезал бюджет — это не таймаут мутанта, а конец ночи.
            return "unchecked" if left < timeout else "timeout"
        return killed if done.returncode != 0 else "survived"

    def _apply(self, m: Mutant) -> str:
        _check(self.runner, (_tool("cosmic-ray"), "apply", m.module, m.operator, str(m.occurrence)))
        diff = _check(self.runner, ("git", "diff", "-U0", "--", m.module))
        return "\n".join(
            line
            for line in diff.splitlines()
            if line[:1] in "+-" and not line.startswith(("+++", "---"))
        )

    def _restore(self, m: Mutant) -> None:
        _check(self.runner, ("git", "checkout", "--", m.module))

    def one(self, m: Mutant) -> Outcome:
        """Этап 1 — тесты области; выживший — этап 2, полный набор."""
        area_cmd = (*_PYTEST, "-n", self.workers, *self.area_tests[m.area])
        title = next(a.title for a in AREAS if a.key == m.area)
        area_timeout = self._measure(m.area, area_cmd, f"тесты области «{title}»")
        if area_timeout is None:
            return Outcome(m, "unchecked")
        try:
            diff = self._apply(m)
            if not diff:
                return Outcome(m, "error", note="cosmic-ray apply не изменил файл")
            first = self._tests(area_cmd, area_timeout, "killed-area")
        except RunError as exc:
            return Outcome(m, "error", note=str(exc)[-300:])
        finally:
            self._restore(m)
        if first != "survived":
            return Outcome(m, first, diff=diff)
        full_cmd = (*_PYTEST, "-n", self.workers)
        full_timeout = self._measure("full", full_cmd, "полный набор тестов")
        if full_timeout is None:
            return Outcome(m, "unchecked", diff=diff, note="выжил на тестах области")
        try:
            self._apply(m)
            second = self._tests(full_cmd, full_timeout, "killed-full")
        finally:
            self._restore(m)
        return Outcome(m, second, diff=diff)

    def run(self, mutants: Sequence[Mutant]) -> list[Outcome]:
        return [self.one(m) if self._left() > 0 else Outcome(m, "unchecked") for m in mutants]


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", type=Path, required=True, help="каталог сеансов и отчёта")
    parser.add_argument("--since", default="24 hours ago", help="окно изменений, формат git")
    parser.add_argument("--base", default="", help="база окна — коммит, вместо --since")
    parser.add_argument("--budget-minutes", type=float, default=DEFAULT_BUDGET_MINUTES)
    parser.add_argument("--workers", default="auto", help="процессы pytest-xdist (-n)")
    return parser.parse_args(argv)


def window_base(args: argparse.Namespace, head: str, runner: Runner) -> tuple[str, str]:
    """База окна и его подпись для отчёта.

    Ночью база — голова прошлой успешной ночи (`--base`, её даёт workflow): cron GitHub
    опаздывал на 5–18 ч, и окно «24 часа от старта» теряло коммиты между ночами (#1040).
    """
    if args.base:
        if runner(("git", "merge-base", "--is-ancestor", args.base, head), None).returncode:
            raise RunError(f"база {args.base} — не предок {head[:8]} или нет в истории")
        return args.base, "от головы прошлой ночи"
    base = _check(runner, ("git", "rev-list", "-1", f"--before={args.since}", "HEAD")).strip()
    if not base:
        raise RunError(f"нет коммита старше «{args.since}» — история склонирована не целиком?")
    return base, args.since


def run(args: argparse.Namespace, runner: Runner = run_command) -> int:
    started = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    if _check(runner, ("git", "status", "--porcelain", "--", "src")).strip():
        raise RunError("в src/ есть незакоммиченные правки — мутации их затёрли бы")
    head = _check(runner, ("git", "rev-parse", "HEAD")).strip()
    base, window = window_base(args, head, runner)
    changed = _check(runner, ("git", "diff", "--name-only", base, head)).splitlines()
    groups = plan(changed)
    tests = {area.key: tests_of(area) for area in AREAS if area.key in groups}
    per_area = [
        prepare_area(area, groups[area.key], tests[area.key], base, args.out, runner)
        for area in AREAS
        if area.key in groups
    ]
    deadline = started + args.budget_minutes * 60
    loop = Loop(runner=runner, deadline=deadline, area_tests=tests, workers=args.workers)
    outcomes = loop.run(interleave(per_area))
    if _check(runner, ("git", "status", "--porcelain", "--", "src")).strip():
        raise RunError("после прогона src/ не восстановлен — git checkout не сработал")
    meta = {
        "base": base,
        "head": head,
        "since": window,
        "files": groups,
        "baseline_seconds": loop.baselines,
        "minutes": round((time.monotonic() - started) / 60, 1),
    }
    write_report(args.out, meta, outcomes, loop.notes, {a.key: a.title for a in AREAS})
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    try:
        return run(args)
    except RunError as exc:
        print(f"mutation_nightly: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
