"""Ночная мутационная проверка (#1040, spec 0092): план, два этапа, бюджет, отчёт.

Команды (git, cosmic-ray, pytest) подменены исполнителем-сценарием: настоящий прогон
идёт только в job `mutation` ночью. Настоящие здесь — шаблоны областей против файлов
репозитория, TOML конфига, схема базы сеанса cosmic-ray и запуск процесса с таймаутом.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from hospitality.tools import mutation_nightly as mn
from hospitality.tools.mutation_areas import AREAS, EXCLUDED_OPERATORS, Area
from hospitality.tools.mutation_report import Mutant, Outcome, render

_ROOT = Path(__file__).resolve().parents[1]

# Схема сеанса cosmic-ray 8.9 (`cosmic_ray/work_db.py`) — её читает pending_mutants.
_SCHEMA = """
CREATE TABLE work_items (job_id VARCHAR NOT NULL, PRIMARY KEY (job_id));
CREATE TABLE mutation_specs (
    module_path VARCHAR, operator_name VARCHAR, operator_args JSON, occurrence INTEGER,
    start_pos_row INTEGER, start_pos_col INTEGER, end_pos_row INTEGER, end_pos_col INTEGER,
    definition_name VARCHAR, job_id VARCHAR NOT NULL, PRIMARY KEY (job_id));
CREATE TABLE work_results (
    worker_outcome VARCHAR(9), output TEXT, test_outcome VARCHAR(11), diff TEXT,
    job_id VARCHAR NOT NULL, PRIMARY KEY (job_id));
"""
_EXAMS = "src/hospitality/modules/mentor/exams.py"
_DIFF = "@@ -218 +218 @@\n-    passed = score >= threshold\n+    passed = score > threshold\n"


def _session(path: Path, rows: Sequence[tuple[str, str, str, int, int]], skipped: set[str]) -> None:
    with sqlite3.connect(path) as db:
        db.executescript(_SCHEMA)
        for job, module, operator, occurrence, line in rows:
            db.execute("INSERT INTO work_items VALUES (?)", (job,))
            db.execute(
                "INSERT INTO mutation_specs VALUES (?, ?, '{}', ?, ?, 0, ?, 1, NULL, ?)",
                (module, operator, occurrence, line, line, job),
            )
            if job in skipped:
                db.execute(
                    "INSERT INTO work_results VALUES ('SKIPPED', 'Filtered git', NULL, NULL, ?)",
                    (job,),
                )


def _mutant(job: str = "j1", area: str = "exam", line: int = 218) -> Mutant:
    return Mutant(area, job, _EXAMS, "core/ReplaceComparisonOperator_GtE_Gt", 0, line)


class Script:
    """Исполнитель-сценарий: ответ по виду команды, часы идут на каждый прогон pytest."""

    def __init__(self, pytest_answer: Callable[[bool, int], mn.Done], *, seconds: float = 10.0):
        self.pytest_answer = pytest_answer
        self.seconds = seconds
        self.now = 0.0
        self.calls: list[tuple[tuple[str, ...], float | None]] = []
        self.applied = 0
        self.diff = _DIFF
        self.apply_code = 0

    def clock(self) -> float:
        return self.now

    def __call__(self, command: Sequence[str], timeout: float | None) -> mn.Done:
        cmd = tuple(command)
        self.calls.append((cmd, timeout))
        if cmd[1:2] == ("apply",):
            self.applied += 1
            return mn.Done(self.apply_code, "нет такого оператора" if self.apply_code else "")
        if cmd[:2] == ("git", "diff"):
            return mn.Done(0, self.diff)
        if cmd[:2] == ("git", "checkout"):
            self.applied = 0
            return mn.Done(0, "")
        assert "pytest" in cmd, cmd
        self.now += self.seconds
        full = cmd[-1] == "auto"
        return self.pytest_answer(full, self.applied)

    def pytest_calls(self) -> list[tuple[tuple[str, ...], float | None]]:
        return [c for c in self.calls if "pytest" in c[0]]


def _loop(script: Script, budget: float = 1000.0) -> mn.Loop:
    return mn.Loop(
        runner=script,
        deadline=budget,
        area_tests={"exam": ["src/hospitality/modules/mentor/tests"]},
        clock=script.clock,
    )


GREEN = mn.Done(0, "ok")
RED = mn.Done(1, "1 failed")
SLOW = mn.Done(-1, "", timed_out=True)


# --- области -------------------------------------------------------------------------


@pytest.mark.parametrize("area", AREAS, ids=lambda a: a.key)
def test_area_patterns_find_files(area: Area) -> None:
    # Переименовали файл — список области правится тем же PR, а не ночью в тишине.
    for pattern in area.sources:
        assert list(_ROOT.glob(pattern)), f"«{area.title}»: шаблон {pattern} не нашёл файлов"
    assert mn.tests_of(area)


def test_area_of_skips_tests_and_non_python() -> None:
    area = mn.area_of(_EXAMS)
    assert area is not None and area.key == "exam"
    assert mn.area_of("src/hospitality/platform/staff_invites.py").key == "login"  # type: ignore[union-attr]
    assert mn.area_of("src/hospitality/modules/mentor/tests/test_exams.py") is None
    assert mn.area_of("src/hospitality/modules/mentor/README.md") is None
    assert mn.area_of("src/hospitality/modules/memos/service.py") is None


def test_plan_groups_by_area_and_drops_deleted_files() -> None:
    groups = mn.plan(
        [
            _EXAMS,
            "src/hospitality/shared/tenancy.py",
            "src/hospitality/platform/deleted_long_ago.py",
            "docs/QUEUE.md",
            _EXAMS,
        ]
    )
    assert groups == {"isolation": ["src/hospitality/shared/tenancy.py"], "exam": [_EXAMS]}


def test_tests_of_stale_pattern_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(mn.RunError, match="не нашёл файлов"):
        mn.tests_of(AREAS[0], root=tmp_path)


@pytest.mark.parametrize(
    ("operator", "excluded"),
    [
        ("core/VariableReplacer", True),
        ("core/RemoveDecorator", True),
        ("core/ReplaceBinaryOperator_Add_BitAnd", True),
        ("core/ReplaceBinaryOperator_Add_Sub", False),
        ("core/ReplaceBinaryOperator_Mod_Add", False),
        ("core/ReplaceComparisonOperator_Lt_Is", True),
        ("core/ReplaceComparisonOperator_IsNot_Is", False),
        ("core/ReplaceComparisonOperator_GtE_Gt", False),
        ("core/NumberReplacer", False),
        ("core/ReplaceAndWithOr", False),
    ],
)
def test_excluded_operators(operator: str, excluded: bool) -> None:
    # Так же, как сводит шаблоны cr-filter-operators (`operators_filter.py`, 8.9).
    pattern = re.compile("|".join(f"(:?{e})" for e in EXCLUDED_OPERATORS))
    assert bool(pattern.match(operator)) is excluded


def test_render_config_is_valid_toml() -> None:
    text = mn.render_config([_EXAMS], ["src/hospitality/modules/mentor/tests"], "abc123")
    config = tomllib.loads(text)["cosmic-ray"]
    assert config["module-path"] == [_EXAMS]
    assert config["filters"]["git-filter"]["branch"] == "abc123"
    assert config["filters"]["operators-filter"]["exclude-operators"] == list(EXCLUDED_OPERATORS)
    assert config["test-command"].endswith(
        "-p no:cacheprovider src/hospitality/modules/mentor/tests"
    )


def test_pending_mutants_skip_filtered(tmp_path: Path) -> None:
    session = tmp_path / "exam.sqlite"
    rows = [
        ("b", _EXAMS, "core/AddNot", 0, 30),
        ("a", _EXAMS, "core/AddNot", 1, 10),
        ("c", _EXAMS, "x", 0, 5),
    ]
    _session(session, rows, skipped={"c"})
    pending = mn.pending_mutants(session, "exam")
    assert [(m.job_id, m.line, m.area) for m in pending] == [("a", 10, "exam"), ("b", 30, "exam")]


def test_interleave_takes_one_per_area_in_turn() -> None:
    a = [_mutant("a1", "isolation"), _mutant("a2", "isolation"), _mutant("a3", "isolation")]
    b = [_mutant("b1", "exam")]
    assert [m.job_id for m in mn.interleave([a, b])] == ["a1", "b1", "a2", "a3"]


# --- два этапа ---------------------------------------------------------------------


def test_killed_by_area_tests_skips_full_suite() -> None:
    script = Script(lambda full, applied: RED if applied else GREEN)
    outcome = _loop(script).one(_mutant())
    assert outcome.verdict == "killed-area"
    assert "+    passed = score > threshold" in outcome.diff and "@@" not in outcome.diff
    assert all(c[0][-1] != "auto" for c in script.pytest_calls())
    assert script.calls[-1][0][:2] == ("git", "checkout")


def test_survivor_goes_to_full_suite() -> None:
    script = Script(lambda full, applied: RED if (full and applied) else GREEN)
    outcome = _loop(script).one(_mutant())
    assert outcome.verdict == "killed-full"
    # Замер области, этап 1, замер полного набора на чистом коде, этап 2.
    assert [(c[0][-1] == "auto") for c in script.pytest_calls()] == [False, False, True, True]
    assert script.calls[-1][0][:2] == ("git", "checkout")


def test_survived_everything_and_timeouts_follow_baseline() -> None:
    script = Script(lambda full, applied: GREEN)
    loop = _loop(script)
    outcome = loop.one(_mutant())
    assert outcome.verdict == "survived"
    expected = 10.0 * mn.TIMEOUT_FACTOR + mn.TIMEOUT_SLACK_SECONDS
    assert loop.timeouts == {"exam": expected, "full": expected}
    assert loop.one(_mutant("j2")).verdict == "survived"
    assert len(script.pytest_calls()) == 6  # замеры — по одному на ночь


def test_timeout_is_not_killed() -> None:
    script = Script(lambda full, applied: SLOW if applied else GREEN)
    assert _loop(script).one(_mutant()).verdict == "timeout"


def test_budget_cut_is_unchecked_not_timeout() -> None:
    script = Script(lambda full, applied: SLOW if applied else GREEN)
    outcomes = _loop(script, budget=50.0).run([_mutant("j1"), _mutant("j2")])
    # Замер съел 10 из 50: срок этапа урезан бюджетом — «не проверен».
    assert outcomes[0].verdict == "unchecked"
    script.now = 60.0
    assert _loop(script, budget=50.0).run([_mutant("j3")])[0].verdict == "unchecked"


def test_red_area_baseline_leaves_mutants_unchecked() -> None:
    script = Script(lambda full, applied: RED)
    loop = _loop(script)
    assert [o.verdict for o in loop.run([_mutant("j1"), _mutant("j2")])] == [
        "unchecked",
        "unchecked",
    ]
    assert len(script.pytest_calls()) == 1
    assert "красные без поломки" in loop.notes[0]


def test_red_full_baseline_leaves_survivor_unconfirmed() -> None:
    script = Script(lambda full, applied: RED if full else GREEN)
    loop = _loop(script)
    outcome = loop.one(_mutant())
    assert (outcome.verdict, outcome.note) == ("unchecked", "выжил на тестах области")
    assert "полный набор" in loop.notes[0]


def test_baseline_out_of_budget_is_noted() -> None:
    script = Script(lambda full, applied: SLOW)
    loop = _loop(script)
    assert loop.one(_mutant()).verdict == "unchecked"
    assert "не уложился в бюджет" in loop.notes[0]


def test_apply_failure_and_empty_diff_are_errors_and_restore() -> None:
    script = Script(lambda full, applied: GREEN)
    script.apply_code = 2
    outcome = _loop(script).one(_mutant())
    assert outcome.verdict == "error" and "нет такого оператора" in outcome.note
    assert script.calls[-1][0][:2] == ("git", "checkout")
    script.apply_code, script.diff = 0, ""
    assert _loop(script).one(_mutant()).verdict == "error"
    assert script.calls[-1][0][:2] == ("git", "checkout")


# --- прогон целиком ----------------------------------------------------------------


class Repo(Script):
    """Сценарий с git и cosmic-ray init: сеанс области появляется по `init`."""

    def __init__(
        self, *, dirty: str = "", base: str = "base0001", changed: str = _EXAMS, ancestor: int = 0
    ) -> None:
        super().__init__(lambda full, applied: RED if applied else GREEN)
        self.git = {"status": dirty, "rev-parse": "head0001\n", "rev-list": base, "diff": changed}
        self.ancestor = ancestor

    def __call__(self, command: Sequence[str], timeout: float | None) -> mn.Done:
        cmd = tuple(command)
        if cmd[:2] == ("git", "merge-base"):
            self.calls.append((cmd, timeout))
            return mn.Done(self.ancestor, "")
        if (
            cmd[0] == "git"
            and cmd[1] in ("status", "rev-parse", "rev-list")
            or cmd[:3]
            == (
                "git",
                "diff",
                "--name-only",
            )
        ):
            self.calls.append((cmd, timeout))
            return mn.Done(0, self.git[cmd[1]])
        if cmd[1:2] == ("init",):
            self.calls.append((cmd, timeout))
            _session(Path(cmd[3]), [("j1", _EXAMS, "core/AddNot", 0, 218)], skipped=set())
            return mn.Done(0, "")
        if cmd[0].endswith(("cr-filter-git", "cr-filter-operators")):
            self.calls.append((cmd, timeout))
            return mn.Done(0, "")
        return super().__call__(cmd, timeout)


def _args(out: Path, base: str = "") -> argparse.Namespace:
    return argparse.Namespace(
        out=out, since="24 hours ago", base=base, budget_minutes=60.0, workers="auto"
    )


def test_run_writes_report(tmp_path: Path) -> None:
    repo = Repo()
    assert mn.run(_args(tmp_path), runner=repo) == 0
    data = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert data["counts"] == {"killed-area": 1}
    assert data["meta"]["files"] == {"exam": [_EXAMS]}
    assert set(data["meta"]["baseline_seconds"]) == {"exam"}  # часы run() — настоящие
    report = (tmp_path / "report.md").read_text()
    assert "| **итого** | 1 | 1 | 0 | 0 | 0 | 0 | 0 |" in report
    assert "Замер наборов на неиспорченном коде: экзамен — " in report
    assert tomllib.loads((tmp_path / "exam.toml").read_text())["cosmic-ray"]["module-path"] == [
        _EXAMS
    ]


def test_run_from_previous_night_head_ignores_since(tmp_path: Path) -> None:
    # Окно смыкается с прошлой ночью, как бы GitHub ни опоздал с cron (#1040, итог пробы).
    repo = Repo(base="")
    assert mn.run(_args(tmp_path, base="prev0001"), runner=repo) == 0
    commands = [cmd for cmd, _ in repo.calls]
    assert ("git", "merge-base", "--is-ancestor", "prev0001", "head0001") in commands
    assert ("git", "diff", "--name-only", "prev0001", "head0001") in commands
    assert not any(cmd[:2] == ("git", "rev-list") for cmd in commands)
    meta = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["meta"]
    assert (meta["base"], meta["since"]) == ("prev0001", "от головы прошлой ночи")


def test_run_refuses_base_outside_history(tmp_path: Path) -> None:
    with pytest.raises(mn.RunError, match="не предок head0001"):
        mn.run(_args(tmp_path, base="gone0001"), runner=Repo(ancestor=1))


def test_run_without_changes_reports_nothing_to_check(tmp_path: Path) -> None:
    assert mn.run(_args(tmp_path), runner=Repo(changed="docs/QUEUE.md\n")) == 0
    assert "проверять нечего" in (tmp_path / "report.md").read_text()


@pytest.mark.parametrize(
    ("repo", "message"),
    [(Repo(dirty=" M src/x.py"), "незакоммиченные"), (Repo(base=""), "нет коммита старше")],
)
def test_run_refuses_broken_start(tmp_path: Path, repo: Repo, message: str) -> None:
    with pytest.raises(mn.RunError, match=message):
        mn.run(_args(tmp_path), runner=repo)


def test_main_reports_run_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(args: argparse.Namespace) -> int:
        raise mn.RunError("git сломан")

    monkeypatch.setattr(mn, "run", broken)
    assert mn.main(["--out", str(tmp_path)]) == 1
    assert "git сломан" in capsys.readouterr().err


def test_run_command_kills_on_timeout() -> None:
    done = mn.run_command([sys.executable, "-c", "print('ок')"], 30)
    assert (done.returncode, done.output.strip(), done.timed_out) == (0, "ок", False)
    slow = mn.run_command([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
    assert slow.timed_out


# --- отчёт -------------------------------------------------------------------------


def test_report_lists_survivors_errors_and_notes() -> None:
    meta = {"base": "base0001aaaa", "head": "head0001bbbb", "since": "24 hours ago"}
    outcomes = [
        Outcome(_mutant("j1"), "survived", diff="-a >= b\n+a > b"),
        Outcome(_mutant("j2"), "timeout"),
        Outcome(_mutant("j3"), "error", note="apply упал"),
    ]
    text = render(meta, outcomes, ["тесты области «экзамен» красные"], {"exam": "экзамен"})
    assert "| экзамен | 3 | 0 | 0 | 1 | 1 | 1 | 0 |" in text
    assert f"`{_EXAMS}:218` — экзамен" in text and "  +a > b" in text
    assert "apply упал" in text and "### Заметки" in text
