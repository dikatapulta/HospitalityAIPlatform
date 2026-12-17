"""Шаг воркера «отметки терминалов в табель» (spec 0096 §3): раз в
`worker_timesheet_sync_interval_seconds`, сбой прохода не роняет цикл (ERR-CLOCK-001).

Сама синхронизация — в `modules/timesheet/tests/test_sync.py`; здесь — только место в цикле.
"""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from hospitality.shared.config import get_settings
from hospitality.worker import run_worker


async def _empty_delivery(*args: object, **kwargs: object) -> int:
    return 0


@pytest.fixture
def quiet_cycle(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr("hospitality.worker.deliver_pending_events", _empty_delivery)
    monkeypatch.setenv("WORKER_CLEANUP_INTERVAL_SECONDS", "3600")
    monkeypatch.setenv("WORKER_REMINDER_INTERVAL_SECONDS", "3600")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "1e-6")
    return monkeypatch


async def _run(iterations: int) -> None:
    get_settings.cache_clear()
    try:
        await run_worker(iterations=iterations)
    finally:
        get_settings.cache_clear()


async def test_sync_runs_first_lap_and_then_by_interval(quiet_cycle: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_sync(**kwargs: object) -> None:
        nonlocal calls
        assert "alert_sender" in kwargs  # тракт алертов о терминалах (#1481)
        calls += 1

    quiet_cycle.setattr("hospitality.worker.timesheet_api.sync_punches", fake_sync)
    quiet_cycle.setenv("WORKER_TIMESHEET_SYNC_INTERVAL_SECONDS", "3600")
    await _run(iterations=3)
    assert calls == 1

    quiet_cycle.setenv("WORKER_TIMESHEET_SYNC_INTERVAL_SECONDS", "0")
    await _run(iterations=2)
    assert calls == 3


async def test_sync_failure_is_logged_and_cycle_goes_on(quiet_cycle: pytest.MonkeyPatch) -> None:
    async def broken_sync(**kwargs: object) -> None:
        raise RuntimeError("db is down")

    quiet_cycle.setattr("hospitality.worker.timesheet_api.sync_punches", broken_sync)
    quiet_cycle.setenv("WORKER_TIMESHEET_SYNC_INTERVAL_SECONDS", "0")
    with capture_logs() as logs:
        await _run(iterations=2)  # не бросает — иначе тест упал бы здесь
    failures = [entry for entry in logs if entry["event"] == "timesheet_sync_failed"]
    assert len(failures) == 2
    assert {entry["error_code"] for entry in failures} == {"ERR-CLOCK-001"}
