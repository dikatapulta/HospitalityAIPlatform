"""Длительности файлов тестов для деления CI на части (#1534).

Части полного прогона (`tests/ci_select.py`) выравниваются по времени, а не по числу
тестов: по числу тестов три части 11.11 разошлись на 1:10 (запись PR #1063 в
`docs/later/`). Вес файла — секунды из `ci_durations.json` рядом: сумма времени его
тестов (подготовка, тест, уборка) по всем процессам pytest части, замер job `tests`
в CI. Файла в замере нет (новый) — медиана замеренных; замера нет совсем — число
тестов, как до #1534.

Запись: `CI_TEST_DURATIONS=<путь>` — job `tests` пишет туда JSON своей части
(главный процесс pytest: под xdist отчёты тестов приходят к нему) и выкладывает
артефактом `durations-<часть>`.

Обновить замер (части разошлись больше чем на минуту): скачать артефакты двух-трёх
зелёных прогонов `main` в пустую папку и свести — время файла от прогона к прогону
плавает на 10–20 с, повтор файла усредняется —

    gh run download <run-id> -p 'durations-*' -D /tmp/durations-<run-id>
    python -m tests.ci_durations /tmp/durations-*/*/*.json

Вес — общий для всех частей одного коммита, поэтому замер правится только коммитом.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

RECORD_ENV = "CI_TEST_DURATIONS"
DURATIONS_FILE = Path(__file__).with_name("ci_durations.json")
_PLUGIN_NAME = "necturn-ci-durations"


def load(path: Path = DURATIONS_FILE) -> dict[str, float]:
    """Замер из файла; файла нет — пустой замер (веса — по числу тестов)."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(name): float(seconds) for name, seconds in data.items()}


def weights(test_counts: Mapping[str, int], measured: Mapping[str, float]) -> dict[str, float]:
    """Вес каждого собранного файла: замер, для нового файла — медиана замеренных."""
    known = [measured[name] for name in test_counts if name in measured]
    if not known:
        return {name: float(count) for name, count in test_counts.items()}
    fallback = statistics.median(known)
    return {name: measured.get(name, fallback) for name in test_counts}


def _test_file(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


class Recorder:
    """Плагин pytest: секунды по файлам тестов, JSON — в конце сессии."""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.seconds: dict[str, float] = defaultdict(float)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.seconds[_test_file(report.nodeid)] += report.duration

    def pytest_sessionfinish(self) -> None:
        self.out.write_text(dump(self.seconds), encoding="utf-8")


def configure(config: pytest.Config) -> None:
    """Включить запись, если задан `CI_TEST_DURATIONS`; только в главном процессе."""
    out = os.environ.get(RECORD_ENV, "")
    if not out or hasattr(config, "workerinput"):
        return
    if config.pluginmanager.has_plugin(_PLUGIN_NAME):
        return
    config.pluginmanager.register(Recorder(Path(out)), _PLUGIN_NAME)


def dump(seconds: Mapping[str, float]) -> str:
    """JSON с путями по алфавиту и десятыми секунды — дифф замера читается глазами."""
    rounded = {name: round(seconds[name], 1) for name in sorted(seconds)}
    return json.dumps(rounded, ensure_ascii=False, indent=1) + "\n"


def merge(parts: Sequence[Path]) -> dict[str, float]:
    """Свести JSON частей одного или нескольких прогонов: файл — среднее его замеров."""
    runs: dict[str, list[float]] = defaultdict(list)
    for part in parts:
        for name, seconds in load(part).items():
            runs[name].append(seconds)
    return {name: statistics.fmean(found) for name, found in runs.items()}


def main(argv: Sequence[str]) -> int:
    if not argv:
        print("использование: python -m tests.ci_durations <durations-K.json>…", file=sys.stderr)
        return 2
    merged = merge([Path(arg) for arg in argv])
    DURATIONS_FILE.write_text(dump(merged), encoding="utf-8")
    total = sum(merged.values())
    print(f"{DURATIONS_FILE.name}: файлов {len(merged)}, всего {total / 60:.1f} мин процессов")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
