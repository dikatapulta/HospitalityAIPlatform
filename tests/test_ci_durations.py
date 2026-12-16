"""Замер длительностей файлов тестов для частей CI (#1534, tests/ci_durations.py).

Обещания: вес — замер, новому файлу — медиана; запись в главном процессе pytest
складывает время по файлам; сведение прогонов усредняет файл.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from tests import ci_durations, ci_select


def test_weights_use_measure_and_median_for_new_files() -> None:
    counts = {"a.py": 50, "b.py": 1, "c.py": 3, "new.py": 900}
    measured = {"a.py": 10.0, "b.py": 70.0, "c.py": 40.0, "gone.py": 999.0}
    # Удалённый файл в замере (gone.py) не влияет ни на веса, ни на медиану.
    assert ci_durations.weights(counts, measured) == {
        "a.py": 10.0,
        "b.py": 70.0,
        "c.py": 40.0,
        "new.py": 40.0,
    }


def test_without_measure_weights_are_test_counts() -> None:
    assert ci_durations.weights({"a.py": 5, "b.py": 2}, {}) == {"a.py": 5.0, "b.py": 2.0}


def test_committed_measure_covers_most_of_the_suite() -> None:
    """Замер в репозитории читается и не пуст: иначе части молча вернутся к числу тестов."""
    measured = ci_durations.load()
    assert len(measured) > 100
    assert all(seconds >= 0 for seconds in measured.values())


def test_slow_file_gets_its_own_shard() -> None:
    # Число тестов разложило бы иначе: в «долгом» файле один тест на 5 минут.
    counts = {"slow.py": 1, "fast_a.py": 40, "fast_b.py": 40}
    measured = {"slow.py": 300.0, "fast_a.py": 20.0, "fast_b.py": 20.0}
    shards = ci_select.assign_shards(ci_durations.weights(counts, measured), 2)
    assert shards["fast_a.py"] == shards["fast_b.py"] != shards["slow.py"]


def _report(nodeid: str, duration: float) -> pytest.TestReport:
    return cast(pytest.TestReport, SimpleNamespace(nodeid=nodeid, duration=duration))


def test_recorder_sums_phases_per_file(tmp_path: Path) -> None:
    out = tmp_path / "durations-1.json"
    recorder = ci_durations.Recorder(out)
    for nodeid, duration in (
        ("tests/test_a.py::test_x", 1.25),  # подготовка
        ("tests/test_a.py::test_x", 2.0),  # тест
        ("tests/test_a.py::test_y[1]", 0.5),
        ("src/pkg/tests/test_b.py::TestC::test_z", 0.04),
    ):
        recorder.pytest_runtest_logreport(_report(nodeid, duration))
    recorder.pytest_sessionfinish()
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "src/pkg/tests/test_b.py": 0.0,
        "tests/test_a.py": 3.8,
    }


class _PluginManager:
    def __init__(self) -> None:
        self.plugins: dict[str, object] = {}

    def has_plugin(self, name: str) -> bool:
        return name in self.plugins

    def register(self, plugin: object, name: str) -> None:
        self.plugins[name] = plugin


def _config(*, worker: bool = False) -> tuple[pytest.Config, _PluginManager]:
    manager = _PluginManager()
    config = SimpleNamespace(pluginmanager=manager)
    if worker:
        config.workerinput = {"workerid": "gw0"}
    return cast(pytest.Config, config), manager


def test_recording_only_with_env_and_only_in_main_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ci_durations.RECORD_ENV, raising=False)
    config, manager = _config()
    ci_durations.configure(config)
    assert manager.plugins == {}

    monkeypatch.setenv(ci_durations.RECORD_ENV, str(tmp_path / "out.json"))
    config, manager = _config(worker=True)
    ci_durations.configure(config)
    assert manager.plugins == {}

    config, manager = _config()
    ci_durations.configure(config)
    ci_durations.configure(config)  # второй conftest с тем же хуком — не второй плагин
    assert len(manager.plugins) == 1


def test_merge_parts_and_average_runs(tmp_path: Path) -> None:
    one = tmp_path / "durations-1.json"
    two = tmp_path / "durations-2.json"
    again = tmp_path / "next-run-durations-1.json"
    one.write_text(json.dumps({"tests/test_a.py": 1.5}), encoding="utf-8")
    two.write_text(json.dumps({"tests/test_b.py": 2.0}), encoding="utf-8")
    again.write_text(json.dumps({"tests/test_a.py": 2.5}), encoding="utf-8")
    assert ci_durations.merge([one, two]) == {"tests/test_a.py": 1.5, "tests/test_b.py": 2.0}
    assert ci_durations.merge([one, two, again]) == {
        "tests/test_a.py": 2.0,
        "tests/test_b.py": 2.0,
    }


def test_main_writes_sorted_measure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "ci_durations.json"
    monkeypatch.setattr(ci_durations, "DURATIONS_FILE", target)
    part = tmp_path / "durations-1.json"
    part.write_text(json.dumps({"tests/test_b.py": 2.04, "tests/test_a.py": 1}), encoding="utf-8")
    assert ci_durations.main([str(part)]) == 0
    assert list(json.loads(target.read_text(encoding="utf-8"))) == [
        "tests/test_a.py",
        "tests/test_b.py",
    ]
    assert ci_durations.main([]) == 2
