"""Самозаселение в воркере (spec 0101 §6–§7): стирание почты — шаг цикла, письма — своя полоса.

Сами шаги — `test_pms_opera_arrivals.py` и `test_arrival_letters.py`; здесь — только их место:
без вызова `purge_arrival_contacts` обещанные «сутки» почты гостя держались бы ни на чём.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from structlog.testing import capture_logs

from hospitality import worker
from hospitality.shared.config import get_settings


async def _nothing(*args: object, **kwargs: object) -> int:
    return 0


@pytest.fixture
def quiet_cycle(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for step in (
        "deliver_pending_events",
        "guests_api.sync_stays_from_pms",
        "prearrival_api.sync_arrivals_from_pms",
        "sales_api.watch_pms_reports",
    ):
        monkeypatch.setattr(f"hospitality.worker.{step}", _nothing)
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "1e-6")
    return monkeypatch


async def _run(iterations: int) -> None:
    get_settings.cache_clear()
    try:
        await worker.run_worker(iterations=iterations)
    finally:
        get_settings.cache_clear()


async def test_guest_emails_are_purged_every_sync_interval(
    quiet_cycle: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def purge() -> int:
        nonlocal calls
        calls += 1
        return 0

    quiet_cycle.setattr("hospitality.worker.purge_arrival_contacts", purge)
    quiet_cycle.setenv("WORKER_PMS_SYNC_INTERVAL_SECONDS", "3600")
    await _run(iterations=3)
    assert calls == 1  # первым кругом и дальше раз в интервал

    quiet_cycle.setenv("WORKER_PMS_SYNC_INTERVAL_SECONDS", "0")
    await _run(iterations=2)
    assert calls == 3


async def _instant_sleep(delay: float) -> None:
    del delay
    await asyncio.get_running_loop().run_in_executor(None, lambda: None)


async def test_letters_lane_repeats_and_survives_a_failure(
    quiet_cycle: pytest.MonkeyPatch,
) -> None:
    """Полоса зовёт шаг с трактом алертов, а упавший проход не роняет следующий."""
    enough = asyncio.Event()
    senders: list[object] = []

    async def letters(*, alert_sender: object) -> int:
        senders.append(alert_sender)
        if len(senders) == 3:
            enough.set()
        raise RuntimeError("db is down")

    async def alerts(text: str) -> None:
        del text

    quiet_cycle.setattr("hospitality.worker.prearrival_api.send_arrival_invites", letters)
    quiet_cycle.setattr("hospitality.worker.asyncio.sleep", _instant_sleep)
    with capture_logs() as logs:
        lane = asyncio.create_task(worker.run_arrival_letters_lane(alerts))
        await asyncio.wait_for(enough.wait(), timeout=10)
        lane.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await lane
    assert set(senders) == {alerts}
    failures = [entry for entry in logs if entry["event"] == "arrival_letters_failed"]
    assert len(failures) >= 2
    assert {entry["error_code"] for entry in failures} == {"ERR-PREARRIVAL-005"}


async def test_worker_starts_and_stops_the_letters_lane(quiet_cycle: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    stopped = False

    async def lane(alert_sender: object) -> None:
        nonlocal stopped
        del alert_sender
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped = True

    async def wait_for_lane(*args: object, **kwargs: object) -> int:
        await asyncio.wait_for(started.wait(), timeout=10)
        return 0

    quiet_cycle.setattr("hospitality.worker.run_arrival_letters_lane", lane)
    quiet_cycle.setattr("hospitality.worker.deliver_pending_events", wait_for_lane)
    await _run(iterations=1)
    assert stopped
