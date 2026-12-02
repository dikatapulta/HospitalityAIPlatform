"""Тесты PR на коде базы — пометка ревьюеру (#1041, spec 0091).

Тест, зелёный и без изменения кода, изменение не проверяет. Job `tests-on-base`
(`.github/workflows/tests-on-base.yml`) берёт тесты, которые PR добавил или изменил,
и гоняет их на коде базы PR (`main`). Все зелёные — пометка «проверь, что они проверяют»:
красный необязательный check. Что пометка значит и чего не значит — spec 0091 §3, что с ней
делает ревьюер — правило 9 PROJECT_EXECUTION_PLAN.

Шаги job — подкоманды: `select` (какие тесты PR тронул), `prepare` (дерево базы, поверх —
файлы каталогов `tests` из PR), `run` (pytest и отчёт). Тот же файл — плагин pytest
(`-p ci_tests_on_base`): пишет итог каждого теста с типом исключения. Job копирует файл
во временный каталог до `prepare` — в дереве базы его может не быть, — поэтому здесь только
стандартная библиотека, пакет `hospitality` не импортируется.
"""

from __future__ import annotations

import argparse
import ast
import copy
import enum
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    import pytest

SELECTION_FILE = "selection.json"
RESULTS_FILE = "results.json"
RESULTS_ENV = "CI_TESTS_ON_BASE_RESULTS"
PLUGIN = Path(__file__).stem

# Сторона тестов — всё под каталогом `tests` любого уровня: tests/ и тесты модулей
# (testpaths в pyproject.toml). Остальное — код: src/, alembic/, ops/, документы.
_TESTS_DIR = "tests"
# Упало само сравнение: assert, pytest.raises без исключения, pytest.fail.
_CHECK_EXCEPTIONS = frozenset({"AssertionError", "Failed"})


class Verdict(enum.StrEnum):
    """Итог тронутого теста на коде базы; порядок — старшинство среди вариантов теста."""

    RED_CHECK = "red_check"
    RED_EARLY = "red_early"
    GREEN = "green"
    NOT_RUN = "not_run"


class Outcome(enum.StrEnum):
    CAUGHT = "caught"
    MARK = "mark"
    UNKNOWN = "unknown"


_RANK = list(Verdict)

TITLES = {
    Outcome.MARK: "Тесты PR зелёные на коде базы — проверь, что они проверяют",
    Outcome.CAUGHT: "Тесты PR краснеют на коде базы — ловят изменение",
    Outcome.UNKNOWN: "Тесты PR на коде базы: о силе проверок сведений нет",
}
_SECTIONS = (
    (Verdict.GREEN, "Зелёные на коде базы"),
    (Verdict.RED_CHECK, "Красные на проверке (assert, pytest.raises, pytest.fail)"),
    (
        Verdict.RED_EARLY,
        "Красные до проверки — импорт, нет функции, другое исключение: о силе проверок не говорят",
    ),
    (Verdict.NOT_RUN, "Не запускались"),
)
MEANING = (
    "Пометка — вопрос ревьюеру, а не блокер: прочитай зелёные тесты — покраснели бы они, "
    "не будь изменения PR? Зелёный и до, и после — норма для теста-запрета («такого не бывает "
    "никогда»: его силу меряет мутационная проверка, #1040), для рефакторинга без изменения "
    "поведения и для правки теста вне изменения кода. Блокер — только по списку правила 9 "
    "(spec 0091)."
)


@dataclass(frozen=True)
class Selection:
    base: str
    head: str
    overlay: list[str]  # файлы каталогов tests, которые PR меняет: их prepare кладёт поверх базы
    files: list[str]  # файлы с тронутыми тестами — их целиком гоняет pytest
    tests: list[str]  # тронутые тесты: «путь::имя» или «путь::Класс::имя»


def is_test_side(path: str) -> bool:
    return _TESTS_DIR in PurePosixPath(path).parts[:-1]


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return is_test_side(path) and name.startswith("test_") and name.endswith(".py")


def _is_test_function(node: ast.stmt) -> TypeGuard[ast.FunctionDef | ast.AsyncFunctionDef]:
    return isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test")


def _fingerprint(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Текст теста без имени, докстринга и форматирования (ast.dump без номеров строк)."""
    bare = copy.deepcopy(node)
    bare.name = ""
    first = bare.body[0] if bare.body else None
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        bare.body = bare.body[1:]
    return ast.dump(bare)


def fingerprints(source: str) -> dict[str, str]:
    """Тесты файла по правилам сборки pytest → отпечаток.

    Функция `test*` модуля и метод `test*` класса `Test*`; имя — «имя» или «Класс::имя».
    Файл, который не разбирается, — без тестов: синтаксическую ошибку покажет `check`.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    found: dict[str, str] = {}
    for node in tree.body:
        if _is_test_function(node):
            found[node.name] = _fingerprint(node)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for item in node.body:
                if _is_test_function(item):
                    found[f"{node.name}::{item.name}"] = _fingerprint(item)
    return found


def _git(*args: str, stdin: str | None = None, strict: bool = False) -> str | None:
    """Вывод git; ошибка — None, а при strict — исключение: job краснеет с причиной."""
    result = subprocess.run(
        ["git", *args], input=stdin, capture_output=True, encoding="utf-8", check=False
    )
    if result.returncode != 0 and strict:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout if result.returncode == 0 else None


def _changes(base: str, head: str) -> list[tuple[str, str]] | None:
    """(статус, путь) изменений PR; `--no-renames` — перенос виден удалением и добавлением."""
    out = _git("diff", "--name-status", "--no-renames", "-z", base, head)
    if out is None:
        return None
    fields = out.split("\0")[:-1]
    return list(zip(fields[::2], fields[1::2], strict=True))


def select() -> tuple[Selection | None, str]:
    """Тронутые тесты проверочного merge-коммита PR (HEAD) или причина пропуска.

    Тронут тест, отпечатка которого нет среди тестов базы в файлах, которые PR меняет или
    удаляет: перенос, переименование и переформатирование тест тронутым не делают — так
    job пропускает рефакторинг. Правка только вспомогательного кода тест не трогает.
    """
    out = _git("rev-list", "--parents", "-n", "1", "HEAD")
    parents = out.split()[1:] if out else []
    if len(parents) != 2:
        return None, "нет проверочного merge-коммита PR — сравнивать не с чем"
    base = parents[0]
    head = (_git("rev-parse", "HEAD") or "").strip()
    changes = _changes(base, head)
    if changes is None:
        return None, "дифф PR не определить"
    present = [path for status, path in changes if status != "D"]
    test_files = sorted(path for path in present if is_test_file(path))
    if not test_files:
        return None, "PR не меняет файлов тестов"
    if all(is_test_side(path) for _, path in changes):
        return None, "PR меняет только тесты: код тот же, что в базе"
    known: set[str] = set()
    for status, path in changes:
        if status != "A" and is_test_file(path):
            known.update(fingerprints(_git("show", f"{base}:{path}") or "").values())
    tests = [
        f"{path}::{name}"
        for path in test_files
        for name, mark in fingerprints(_git("show", f"{head}:{path}") or "").items()
        if mark not in known
    ]
    if not tests:
        return None, "тела тестов не изменились: перенос, переименование, формат или помощники"
    files = sorted({test.split("::", 1)[0] for test in tests})
    overlay = sorted(path for path in present if is_test_side(path))
    why = f"тронутых тестов {len(tests)}, файлов {len(files)}"
    return Selection(base, head, overlay, files, tests), why


def prepare(selection: Selection) -> None:
    """Рабочее дерево — база PR, поверх — файлы каталогов tests, которые PR меняет."""
    _git("checkout", "-q", "--detach", selection.base, strict=True)
    if selection.overlay:
        _git(
            "--literal-pathspecs",
            "checkout",
            selection.head,
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            stdin="\0".join(selection.overlay),
            strict=True,
        )


def run_pytest(files: Sequence[str], results: Path) -> int:
    """pytest по файлам целиком с этим модулем плагином; код выхода pytest."""
    env = dict(os.environ)
    env[RESULTS_ENV] = str(results)
    paths = (str(Path(__file__).resolve().parent), env.get("PYTHONPATH", ""))
    env["PYTHONPATH"] = os.pathsep.join(path for path in paths if path)
    command = [sys.executable, "-m", "pytest", "--no-cov", "-p", "no:cacheprovider"]
    # Файл, упавший на сборке, не останавливает остальные: по умолчанию pytest прерывает
    # весь прогон (проба на PR #1269: новый файл падал на импорте, изменённый не запускался).
    command += ["--continue-on-collection-errors", "-p", PLUGIN, f"--rootdir={Path.cwd()}"]
    command += files
    return subprocess.run(command, env=env, check=False).returncode


# --- плагин pytest: итог каждой фазы теста и тип исключения ---------------------------

_REPORTS: list[dict[str, str]] = []
_EXCEPTIONS: dict[tuple[str, str], str] = {}


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _REPORTS.append({"nodeid": report.nodeid, "when": report.when, "outcome": report.outcome})


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed:
        _REPORTS.append({"nodeid": report.nodeid, "when": "collect", "outcome": "failed"})


def pytest_exception_interact(
    node: pytest.Item | pytest.Collector, call: pytest.CallInfo[object]
) -> None:
    if call.excinfo is None:
        return
    error = call.excinfo.value
    # Сборка файла заворачивает ImportError в CollectError — имя причины полезнее.
    if type(error).__name__ == "CollectError" and error.__cause__ is not None:
        error = error.__cause__
    _EXCEPTIONS[(node.nodeid, call.when)] = type(error).__name__


def pytest_sessionfinish() -> None:
    target = os.environ.get(RESULTS_ENV)
    if target:
        rows = [
            {**row, "exc": _EXCEPTIONS.get((row["nodeid"], row["when"]), "")} for row in _REPORTS
        ]
        Path(target).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


# --- итог -----------------------------------------------------------------------------


def _variant(rows: Sequence[Mapping[str, str]]) -> tuple[Verdict, str]:
    for row in rows:
        if row["outcome"] == "failed":
            exc = row.get("exc") or "ошибка"
            if row["when"] == "call" and exc in _CHECK_EXCEPTIONS:
                return Verdict.RED_CHECK, exc
            return Verdict.RED_EARLY, exc if row["when"] == "call" else f"{exc} ({row['when']})"
    if any(row["when"] == "call" and row["outcome"] == "passed" for row in rows):
        return Verdict.GREEN, ""
    return Verdict.NOT_RUN, "пропущен"


def classify(
    tests: Sequence[str], rows: Sequence[Mapping[str, str]]
) -> dict[str, tuple[Verdict, str]]:
    """Тронутый тест → итог; у параметризованного — старший итог его вариантов."""
    verdicts: dict[str, tuple[Verdict, str]] = {}
    for test in tests:
        file, _, rest = test.partition("::")
        owners = {file, f"{file}::{rest.split('::')[0]}"} if "::" in rest else {file}
        broken = [row for row in rows if row["when"] == "collect" and row["nodeid"] in owners]
        if broken:
            verdicts[test] = (Verdict.RED_EARLY, f"сборка: {broken[0].get('exc') or 'ошибка'}")
            continue
        variants: dict[str, list[Mapping[str, str]]] = {}
        for row in rows:
            nodeid = row["nodeid"]
            if row["when"] != "collect" and (nodeid == test or nodeid.startswith(test + "[")):
                variants.setdefault(nodeid, []).append(row)
        found = sorted(
            (_variant(group) for group in variants.values()),
            key=lambda item: _RANK.index(item[0]),
        )
        verdicts[test] = found[0] if found else (Verdict.NOT_RUN, "не собран")
    return verdicts


def decide(verdicts: Mapping[str, tuple[Verdict, str]]) -> Outcome:
    kinds = {verdict for verdict, _ in verdicts.values()}
    if Verdict.RED_CHECK in kinds:
        return Outcome.CAUGHT
    if Verdict.GREEN in kinds:
        return Outcome.MARK
    return Outcome.UNKNOWN


def render(
    outcome: Outcome, verdicts: Mapping[str, tuple[Verdict, str]], pytest_code: int | None
) -> list[str]:
    """Строки отчёта под заголовком; pytest_code — когда pytest не дошёл до тестов."""
    lines: list[str] = []
    for kind, header in _SECTIONS:
        found = [
            (test, why) for test, (verdict, why) in sorted(verdicts.items()) if verdict == kind
        ]
        if found:
            lines.append(f"{header}:")
            lines += [f"- {test}" + (f" — {why}" if why else "") for test, why in found]
    if pytest_code is not None:
        lines.append(
            f"pytest не дошёл до тестов (код {pytest_code}): обычно conftest PR зовёт код, "
            "которого в базе нет."
        )
    if outcome is Outcome.MARK:
        lines.append(MEANING)
    return lines


def _escape(text: str, *, prop: bool = False) -> str:
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def announce(level: str | None, title: str, lines: Sequence[str]) -> None:
    """Отчёт — в журнал job, сводку прогона и аннотацию (её печатает `gh run view`)."""
    print(title, *lines, sep="\n")
    if level:
        # Заголовок — и первой строкой текста: `gh run view` печатает только текст.
        body = _escape("\n".join([title, *lines]))
        print(f"::{level} title={_escape(title, prop=True)}::{body}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join([f"### {title}", "", *lines, ""]) + "\n")


def _output(name: str, value: str) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")
    else:
        print(f"{name}={value}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("step", choices=("select", "prepare", "run"))
    parser.add_argument("--work", type=Path, required=True, help="каталог вне рабочего дерева")
    args = parser.parse_args(argv)
    work: Path = args.work
    if args.step == "select":
        selection, why = select()
        print(f"ci_tests_on_base: {why}", file=sys.stderr)
        if selection is None:
            announce(None, "Тесты PR на коде базы: проверять нечего", [why])
        else:
            work.mkdir(parents=True, exist_ok=True)
            text = json.dumps(asdict(selection), ensure_ascii=False, indent=1)
            (work / SELECTION_FILE).write_text(text, encoding="utf-8")
        _output("run", "true" if selection else "false")
        return 0
    selection = Selection(**json.loads((work / SELECTION_FILE).read_text(encoding="utf-8")))
    if args.step == "prepare":
        prepare(selection)
        return 0
    results = work / RESULTS_FILE
    code = run_pytest(selection.files, results)
    rows: list[dict[str, str]] = (
        json.loads(results.read_text(encoding="utf-8")) if results.exists() else []
    )
    verdicts = classify(selection.tests, rows)
    outcome = decide(verdicts)
    lines = render(outcome, verdicts, None if results.exists() else code)
    announce("error" if outcome is Outcome.MARK else "notice", TITLES[outcome], lines)
    return 1 if outcome is Outcome.MARK else 0


if __name__ == "__main__":
    raise SystemExit(main())
