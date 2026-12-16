"""Синхронизация отметок с источником (spec 0096 §3, §10): курсор, повтор, изоляция, сбой."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet import sync
from hospitality.modules.timesheet.models import TimesheetPunch, TimesheetSyncState
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal, configure
from hospitality.shared import metrics
from hospitality.shared.db import session_scope
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context

_START = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


def _punch(minutes: int, clock_user_id: str = "17") -> ClockPunch:
    return ClockPunch(
        terminal_key="entrance",
        clock_user_id=clock_user_id,
        punched_at=_START + timedelta(minutes=minutes),
        direction=ClockDirection.IN,
    )


async def _stored(hotel: Hotel) -> list[tuple[str, datetime]]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                select(TimesheetPunch.clock_user_id, TimesheetPunch.punched_at).order_by(
                    TimesheetPunch.punched_at
                )
            )
            return [(number, moment) for number, moment in rows]


async def _state(hotel: Hotel) -> TimesheetSyncState | None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await session.get(TimesheetSyncState, hotel.tenant_id)


async def test_sync_takes_all_batches_and_saves_cursor(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    fake_time_clock.publish(hotel.tenant_id, [_punch(minute) for minute in range(5)])

    assert await timesheet_api.sync_punches() == 5

    assert [moment for _, moment in await _stored(hotel)] == [
        _START + timedelta(minutes=minute) for minute in range(5)
    ]
    state = await _state(hotel)
    assert state is not None and state.cursor == "5" and state.last_synced_at is not None

    fake_time_clock.publish(hotel.tenant_id, [_punch(90, "18")])
    assert await timesheet_api.sync_punches() == 1
    assert await timesheet_api.sync_punches() == 0
    assert len(await _stored(hotel)) == 6


async def test_lost_cursor_repeats_batch_without_duplicates(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    """P-8: проход, чей курсор не сохранился, повторяет пачку — отметок не становится больше."""
    fake_time_clock.publish(hotel.tenant_id, [_punch(0), _punch(1), _punch(1)])
    assert await timesheet_api.sync_punches() == 2
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            state = await session.get(TimesheetSyncState, hotel.tenant_id)
            assert state is not None
            state.cursor = None

    assert await timesheet_api.sync_punches() == 0
    assert len(await _stored(hotel)) == 2


async def test_cursor_is_kept_with_the_batch_when_insert_fails(
    hotel: Hotel, fake_time_clock: TerminalJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Курсор и пачка — одна транзакция: упала вставка — курсор прежний, пачка придёт снова."""
    fake_time_clock.publish(hotel.tenant_id, [_punch(0), _punch(1), _punch(2)])
    assert await timesheet_api.sync_punches() == 3
    fake_time_clock.publish(hotel.tenant_id, [_punch(30)])

    async def broken(*_args: object) -> int:
        raise RuntimeError("database blinked")

    monkeypatch.setattr(sync, "ingest_punches", broken)
    failed_before = metrics.time_clock_sync_total.labels(outcome="failed")._value.get()
    assert await timesheet_api.sync_punches() == 0
    assert metrics.time_clock_sync_total.labels(outcome="failed")._value.get() == failed_before + 1
    state = await _state(hotel)
    assert state is not None and state.cursor == "3"

    monkeypatch.undo()
    assert await timesheet_api.sync_punches() == 1


async def test_hotel_without_timesheet_is_not_synced(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await configure(hotel.tenant_id, enabled=False)
    fake_time_clock.publish(hotel.tenant_id, [_punch(0)])

    assert await timesheet_api.sync_punches() == 0
    assert await _state(hotel) is None


async def test_hotels_are_synced_separately(
    hotel: Hotel, other_hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    fake_time_clock.publish(hotel.tenant_id, [_punch(0)])
    fake_time_clock.publish(other_hotel.tenant_id, [_punch(0), _punch(5, "99")])

    assert await timesheet_api.sync_punches() == 3

    assert await _stored(hotel) == [("17", _START)]
    assert [number for number, _ in await _stored(other_hotel)] == ["17", "99"]


async def test_failing_hotel_does_not_stop_others(
    hotel: Hotel,
    other_hotel: Hotel,
    fake_time_clock: TerminalJournal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_time_clock.publish(hotel.tenant_id, [_punch(0)])
    fake_time_clock.publish(other_hotel.tenant_id, [_punch(0)])
    real_fetch = fake_time_clock.fetch_punches

    async def fetch(tenant_id, *, cursor):  # type: ignore[no-untyped-def]
        if tenant_id == hotel.tenant_id:
            raise ConnectionError("terminal is silent")
        return await real_fetch(tenant_id, cursor=cursor)

    monkeypatch.setattr(fake_time_clock, "fetch_punches", fetch)

    assert await timesheet_api.sync_punches() == 1
    assert await _stored(hotel) == []
    assert len(await _stored(other_hotel)) == 1


async def test_many_batches_are_taken_over_several_passes(
    hotel: Hotel, fake_time_clock: TerminalJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "MAX_BATCHES_PER_PASS", 2)
    fake_time_clock.publish(hotel.tenant_id, [_punch(minute) for minute in range(7)])

    assert await timesheet_api.sync_punches() == 4
    assert await timesheet_api.sync_punches() == 3
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(TimesheetPunch)) == 7
