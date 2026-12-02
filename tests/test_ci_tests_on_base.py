"""Тесты PR на коде базы (#1041, spec 0091, `hospitality.tools.ci_tests_on_base`).

Git — настоящий, во временном репозитории: проверочный merge-коммит PR собирается так же,
как у GitHub (`main` первым родителем). Сквозные тесты гоняют копию инструмента шагами
job `tests-on-base` — select, prepare, run — с настоящим pytest.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from hospitality.tools import ci_tests_on_base as tob
from hospitality.tools.ci_tests_on_base import Outcome, Verdict

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "tests-on-base.yml"
_CI = _ROOT / ".github" / "workflows" / "ci.yml"


@pytest.mark.parametrize(
    ("path", "side", "test_file"),
    [
        ("tests/test_x.py", True, True),
        ("tests/smoke/test_s.py", True, True),
        ("src/hospitality/modules/requests/tests/test_api.py", True, True),
        ("tests/conftest.py", True, False),
        ("src/hospitality/modules/requests/tests/fixtures/a.json", True, False),
        ("src/hospitality/tools/ci_tests_on_base.py", False, False),
        ("src/hospitality/tools/test_like_name.py", False, False),
        ("docs/tests.md", False, False),
        ("tests", False, False),
    ],
)
def test_test_side_and_test_files(path: str, side: bool, test_file: bool) -> None:
    assert tob.is_test_side(path) is side
    assert tob.is_test_file(path) is test_file


_SOURCE = '''
import pytest


def test_a():
    """Старый докстринг."""
    assert f(1) == 2


class TestB:
    def test_c(self):
        assert True


class Helper:
    def test_not_collected(self):
        assert True


def helper():
    return 1
'''


def test_fingerprints_follow_pytest_collection() -> None:
    assert sorted(tob.fingerprints(_SOURCE)) == ["TestB::test_c", "test_a"]


def test_fingerprint_ignores_name_docstring_and_format() -> None:
    moved = 'def test_renamed():\n    """Новый."""\n    assert f( 1 )==2  # комментарий\n'
    assert tob.fingerprints(moved)["test_renamed"] == tob.fingerprints(_SOURCE)["test_a"]


def test_fingerprint_sees_body_and_decorators() -> None:
    old = tob.fingerprints(_SOURCE)["test_a"]
    body = "def test_a():\n    assert f(1) == 3\n"
    marked = "@pytest.mark.slow\ndef test_a():\n    assert f(1) == 2\n"
    assert tob.fingerprints(body)["test_a"] != old
    assert tob.fingerprints(marked)["test_a"] != old


def test_unparsable_file_has_no_tests() -> None:
    assert tob.fingerprints("def test_x(:\n") == {}


# --- git ------------------------------------------------------------------------------

_INI = "[pytest]\npythonpath = src\n"
_CALC = "def clamp(x):\n    return x\n"
_CALC_PR = "def clamp(x):\n    return min(x, 10)\n"
_TESTS = "from calc import clamp\n\n\ndef test_clamp_keeps_value():\n    assert clamp(3) == 3\n"
_CAPS = "\n\ndef test_clamp_caps():\n    assert clamp(99) == 10\n"
_SMALL = "\n\ndef test_clamp_small():\n    assert clamp(4) == 4\n"


@dataclass
class Repo:
    path: Path

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.path, capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None], message: str = "правка") -> None:
        for name, text in files.items():
            target = self.path / name
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def pr(self, files: dict[str, str | None]) -> None:
        """Ветка PR от main и проверочный merge-коммит, как `refs/pull/N/merge` у GitHub."""
        self.git("checkout", "-q", "-b", "feature")
        self.commit(files)
        self.git("checkout", "-q", "main")
        self.commit({"src/other.py": "y = 2\n"}, "main ушёл вперёд")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "feature")

    def read(self, name: str) -> str | None:
        target = self.path / name
        return target.read_text(encoding="utf-8") if target.exists() else None


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for name, value in {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }.items():
        monkeypatch.setenv(name, value)
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    monkeypatch.chdir(path)
    result = Repo(path)
    result.commit(
        {
            "pytest.ini": _INI,
            "src/calc.py": _CALC,
            "src/other.py": "y = 1\n",
            "tests/test_calc.py": _TESTS,
        },
        "начало",
    )
    return result


def test_select_takes_new_tests_only(repo: Repo) -> None:
    repo.pr({"src/calc.py": _CALC_PR, "tests/test_calc.py": _TESTS + _CAPS})
    selection, why = tob.select()
    assert selection is not None, why
    assert selection.tests == ["tests/test_calc.py::test_clamp_caps"]
    assert selection.files == ["tests/test_calc.py"]
    assert selection.base == repo.git("rev-parse", "HEAD^1")
    assert selection.head == repo.git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ({"src/calc.py": _CALC_PR}, "не меняет файлов тестов"),
        ({"tests/test_calc.py": _TESTS + _CAPS}, "только тесты"),
        # Перенос с переименованием и правка кода: тела тестов те же — рефакторинг.
        (
            {
                "src/calc.py": _CALC_PR,
                "tests/test_calc.py": None,
                "tests/test_moved.py": _TESTS.replace("keeps_value", "returns_small"),
            },
            "тела тестов не изменились",
        ),
    ],
)
def test_select_skips(repo: Repo, files: dict[str, str | None], why: str) -> None:
    repo.pr(files)
    selection, reason = tob.select()
    assert selection is None
    assert why in reason


def test_select_without_merge_commit_skips(repo: Repo) -> None:
    repo.commit({"src/calc.py": _CALC_PR, "tests/test_calc.py": _TESTS + _CAPS})
    assert tob.select() == (None, "нет проверочного merge-коммита PR — сравнивать не с чем")


def test_prepare_puts_pr_tests_over_base_code(repo: Repo) -> None:
    repo.pr(
        {
            "src/calc.py": _CALC_PR,
            "src/newmod.py": "Z = 1\n",
            "tests/test_calc.py": _TESTS + _CAPS,
            "tests/helpers.py": "H = 1\n",
        }
    )
    selection, _ = tob.select()
    assert selection is not None
    tob.prepare(selection)
    assert repo.read("src/calc.py") == _CALC
    assert repo.read("src/newmod.py") is None
    assert repo.read("src/other.py") == "y = 2\n"
    assert repo.read("tests/test_calc.py") == _TESTS + _CAPS
    assert repo.read("tests/helpers.py") == "H = 1\n"


# --- итог -----------------------------------------------------------------------------


def _row(nodeid: str, when: str, outcome: str, exc: str = "") -> dict[str, str]:
    return {"nodeid": nodeid, "when": when, "outcome": outcome, "exc": exc}


def test_classify_tells_check_from_early_failure() -> None:
    rows = [
        _row("t.py::test_check", "setup", "passed"),
        _row("t.py::test_check", "call", "failed", "AssertionError"),
        _row("t.py::test_fail", "call", "failed", "Failed"),
        _row("t.py::test_name", "call", "failed", "AttributeError"),
        _row("t.py::test_fixture", "setup", "failed", "FixtureLookupError"),
        _row("t.py::test_green", "setup", "passed"),
        _row("t.py::test_green", "call", "passed"),
        _row("t.py::test_green", "teardown", "passed"),
        _row("t.py::test_skip", "setup", "skipped"),
        _row("t.py::TestK", "collect", "failed", "ImportError"),
        _row("u.py", "collect", "failed"),
    ]
    tests = [
        "t.py::test_check",
        "t.py::test_fail",
        "t.py::test_name",
        "t.py::test_fixture",
        "t.py::test_green",
        "t.py::test_skip",
        "t.py::test_gone",
        "t.py::TestK::test_m",
        "u.py::test_u",
    ]
    assert tob.classify(tests, rows) == {
        "t.py::test_check": (Verdict.RED_CHECK, "AssertionError"),
        "t.py::test_fail": (Verdict.RED_CHECK, "Failed"),
        "t.py::test_name": (Verdict.RED_EARLY, "AttributeError"),
        "t.py::test_fixture": (Verdict.RED_EARLY, "FixtureLookupError (setup)"),
        "t.py::test_green": (Verdict.GREEN, ""),
        "t.py::test_skip": (Verdict.NOT_RUN, "пропущен"),
        "t.py::test_gone": (Verdict.NOT_RUN, "не собран"),
        "t.py::TestK::test_m": (Verdict.RED_EARLY, "сборка: ImportError"),
        "u.py::test_u": (Verdict.RED_EARLY, "сборка: ошибка"),
    }


def test_classify_takes_worst_variant_and_exact_name() -> None:
    rows = [
        _row("t.py::test_p[1]", "call", "passed"),
        _row("t.py::test_p[2]", "call", "failed", "AssertionError"),
        _row("t.py::test_q[a]", "call", "passed"),
        _row("t.py::test_q[b]", "call", "failed", "TypeError"),
        # Другой тест с тем же началом имени — не вариант test_p.
        _row("t.py::test_pq", "call", "failed", "AssertionError"),
        _row("t.py::test_r", "call", "passed"),
    ]
    verdicts = tob.classify(["t.py::test_p", "t.py::test_q", "t.py::test_r"], rows)
    assert verdicts == {
        "t.py::test_p": (Verdict.RED_CHECK, "AssertionError"),
        "t.py::test_q": (Verdict.RED_EARLY, "TypeError"),
        "t.py::test_r": (Verdict.GREEN, ""),
    }


@pytest.mark.parametrize(
    ("kinds", "outcome"),
    [
        ([Verdict.GREEN, Verdict.RED_CHECK, Verdict.RED_EARLY], Outcome.CAUGHT),
        ([Verdict.GREEN, Verdict.RED_EARLY, Verdict.NOT_RUN], Outcome.MARK),
        ([Verdict.RED_EARLY, Verdict.NOT_RUN], Outcome.UNKNOWN),
    ],
)
def test_decide(kinds: list[Verdict], outcome: Outcome) -> None:
    verdicts = {f"t.py::test_{index}": (kind, "") for index, kind in enumerate(kinds)}
    assert tob.decide(verdicts) is outcome


def test_render_names_tests_and_meaning_only_for_mark() -> None:
    verdicts = {
        "t.py::test_g": (Verdict.GREEN, ""),
        "t.py::test_e": (Verdict.RED_EARLY, "ModuleNotFoundError"),
    }
    lines = tob.render(Outcome.MARK, verdicts, None)
    assert "- t.py::test_g" in lines
    assert "- t.py::test_e — ModuleNotFoundError" in lines
    assert lines[-1] == tob.MEANING
    unknown = tob.render(Outcome.UNKNOWN, {}, 4)
    assert tob.MEANING not in unknown
    assert any("pytest не дошёл до тестов (код 4)" in line for line in unknown)


def test_plugin_records_phase_outcome_and_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tob, "_REPORTS", [])
    monkeypatch.setattr(tob, "_EXCEPTIONS", {})
    target = tmp_path / "results.json"
    monkeypatch.setenv(tob.RESULTS_ENV, str(target))

    def fake(**fields: Any) -> Any:
        return cast(Any, SimpleNamespace(**fields))

    class CollectError(Exception):
        """Как у pytest: сборка файла заворачивает ошибку импорта."""

    wrapped = CollectError("ImportError while importing test module")
    wrapped.__cause__ = ModuleNotFoundError("calc")
    chained = ValueError("вызов")
    chained.__cause__ = KeyError("причина")

    tob.pytest_runtest_logreport(fake(nodeid="t.py::test_a", when="call", outcome="failed"))
    tob.pytest_exception_interact(
        fake(nodeid="t.py::test_a"), fake(when="call", excinfo=fake(value=AssertionError()))
    )
    tob.pytest_runtest_logreport(fake(nodeid="t.py::test_b", when="call", outcome="failed"))
    tob.pytest_exception_interact(
        fake(nodeid="t.py::test_b"), fake(when="call", excinfo=fake(value=chained))
    )
    tob.pytest_collectreport(fake(nodeid="u.py", failed=True))
    tob.pytest_collectreport(fake(nodeid="v.py", failed=False))
    tob.pytest_exception_interact(
        fake(nodeid="u.py"), fake(when="collect", excinfo=fake(value=wrapped))
    )
    tob.pytest_exception_interact(fake(nodeid="w.py"), fake(when="call", excinfo=None))
    tob.pytest_sessionfinish()
    assert json.loads(target.read_text(encoding="utf-8")) == [
        _row("t.py::test_a", "call", "failed", "AssertionError"),
        # Цепочка исключений вызова — тип самого исключения, а не причины.
        _row("t.py::test_b", "call", "failed", "ValueError"),
        _row("u.py", "collect", "failed", "ModuleNotFoundError"),
    ]


def test_announce_escapes_annotation_and_writes_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    tob.announce("error", "Да, так: 100%", ["- a", "- b"])
    out = capsys.readouterr().out
    assert "::error title=Да%2C так%3A 100%25::Да, так: 100%25%0A- a%0A- b" in out
    assert summary.read_text(encoding="utf-8") == "### Да, так: 100%\n\n- a\n- b\n\n"


# --- шаги job целиком -----------------------------------------------------------------


def _job(repo: Repo, work: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Шаги workflow: копия инструмента вне дерева, select, prepare, run."""
    work.mkdir()
    tool = work / "ci_tests_on_base.py"
    shutil.copy(tob.__file__, tool)
    env = dict(os.environ)
    env["GITHUB_OUTPUT"] = str(work / "output")
    env["GITHUB_STEP_SUMMARY"] = str(work / "summary.md")
    for step in ("select", "prepare"):
        done = subprocess.run(
            [sys.executable, str(tool), step, "--work", str(work)],
            cwd=repo.path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
    assert (work / "output").read_text(encoding="utf-8") == "run=true\n"
    run = subprocess.run(
        [sys.executable, str(tool), "run", "--work", str(work)],
        cwd=repo.path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return run, work / "summary.md"


def test_job_marks_tests_green_on_base(repo: Repo, tmp_path: Path) -> None:
    repo.pr({"src/calc.py": _CALC_PR, "tests/test_calc.py": _TESTS + _SMALL})
    run, summary = _job(repo, tmp_path / "work")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "::error title=Тесты PR зелёные на коде базы" in run.stdout
    assert "- tests/test_calc.py::test_clamp_small" in summary.read_text(encoding="utf-8")


def test_job_passes_when_a_test_catches_the_change(repo: Repo, tmp_path: Path) -> None:
    repo.pr({"src/calc.py": _CALC_PR, "tests/test_calc.py": _TESTS + _SMALL + _CAPS})
    run, summary = _job(repo, tmp_path / "work")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "::notice title=Тесты PR краснеют на коде базы" in run.stdout
    text = summary.read_text(encoding="utf-8")
    assert "- tests/test_calc.py::test_clamp_caps — AssertionError" in text
    assert "- tests/test_calc.py::test_clamp_small" in text


def test_job_tells_missing_code_from_weak_test(repo: Repo, tmp_path: Path) -> None:
    # Новая функция: на коде базы тест падает на импорте — о силе проверки сведений нет.
    new = "from calc import triple\n\n\ndef test_triple():\n    assert triple(2) == 6\n"
    repo.pr(
        {"src/calc.py": _CALC + "\n\ndef triple(x):\n    return 3 * x\n", "tests/test_new.py": new}
    )
    run, summary = _job(repo, tmp_path / "work")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "::notice title=Тесты PR на коде базы%3A о силе проверок сведений нет" in run.stdout
    assert "test_new.py::test_triple — сборка: ImportError" in summary.read_text(encoding="utf-8")


def test_job_runs_other_files_past_a_broken_one(repo: Repo, tmp_path: Path) -> None:
    # Проба на PR #1269: pytest по умолчанию прерывает прогон на ошибке сборки,
    # и изменённый тест в соседнем файле не запускался вовсе.
    new = "from calc import triple\n\n\ndef test_triple():\n    assert triple(2) == 6\n"
    code = _CALC_PR + "\n\ndef triple(x):\n    return 3 * x\n"
    repo.pr({"src/calc.py": code, "tests/test_calc.py": _TESTS + _CAPS, "tests/test_new.py": new})
    run, summary = _job(repo, tmp_path / "work")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "- tests/test_calc.py::test_clamp_caps — AssertionError" in summary.read_text(
        encoding="utf-8"
    )


def test_main_in_process(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Те же шаги в процессе тестов — их строки видит покрытие (подпроцессы оно не меряет).
    work = tmp_path / "work"
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    repo.pr({"src/calc.py": _CALC_PR, "tests/test_calc.py": _TESTS + _SMALL})
    assert tob.main(["select", "--work", str(work)]) == 0
    assert tob.main(["prepare", "--work", str(work)]) == 0
    assert tob.main(["run", "--work", str(work)]) == 1
    assert output.read_text(encoding="utf-8") == "run=true\n"
    assert "::error title=Тесты PR зелёные на коде базы" in capsys.readouterr().out


def test_main_select_skip_prints_output_without_github(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    repo.pr({"src/calc.py": _CALC_PR})
    assert tob.main(["select", "--work", str(tmp_path / "work")]) == 0
    out = capsys.readouterr().out
    assert "PR не меняет файлов тестов" in out
    assert out.endswith("run=false\n")
    assert not (tmp_path / "work").exists()


def test_prepare_fails_loudly(repo: Repo) -> None:
    missing = "0" * 40
    with pytest.raises(RuntimeError, match="git checkout"):
        tob.prepare(tob.Selection(missing, missing, [], [], []))


# --- workflow -------------------------------------------------------------------------


def test_workflow_is_pull_request_only_and_skips_drafts() -> None:
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML читает ключ `on` как True.
    assert workflow[True] == {
        "pull_request": {"types": ["opened", "synchronize", "reopened", "ready_for_review"]}
    }
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["tests-on-base"]
    assert "draft" in job["if"]
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "cp src/hospitality/tools/ci_tests_on_base.py" in runs
    for step in ("select", "prepare", "run"):
        assert f'ci_tests_on_base.py" {step} --work' in runs


def test_ci_check_does_not_wait_for_the_mark() -> None:
    # Необязательный check: required `check` и очередь слияния его не ждут (spec 0091).
    jobs = yaml.safe_load(_CI.read_text(encoding="utf-8"))["jobs"]
    assert "tests-on-base" not in jobs
    assert "tests-on-base" not in jobs["check"]["needs"]
