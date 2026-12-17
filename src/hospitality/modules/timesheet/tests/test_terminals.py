"""Наблюдение за терминалами (spec 0096 §8, #1481): молчание, очищенный журнал, часы, сброс
курсора — алерт команде один на эпизод, плашки ведущему табель, возраст синхронизации."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet import terminals
from hospitality.modules.timesheet.models import TimesheetSyncState
from hospitality.modules.timesheet.terminal_models import TimesheetTerminal
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal, configure
from hospitality.shared import metrics
from hospitality.shared.db import session_scope
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch, TerminalFailure
from hospitality.shared.tenancy import tenant_context

_T0 = datetime(2026, 12, 17, 3, 0, tzinfo=UTC)
_KEY = "entrance"
_NAME = "Служебный вход"


class Clock:
    """Часы наблюдения: тест двигает «сейчас» прохода, не трогая часы базы."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = _T0
        monkeypatch.setattr(terminals, "utc_now", lambda: self.now)

    def at(self, minutes: int) -> None:
        self.now = _T0 + timedelta(minutes=minutes)


class Alerts(list[str]):
    async def __call__(self, text: str) -> None:
        self.append(text)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


@pytest.fixture
def terminal(hotel: Hotel, fake_time_clock: TerminalJournal) -> TerminalJournal:
    fake_time_clock.add_terminal(hotel.tenant_id, _KEY, _NAME)
    return fake_time_clock


async def _notices(hotel: Hotel) -> list[timesheet_api.TerminalNotice]:
    with tenant_context(hotel.tenant_id):
        return await timesheet_api.list_terminal_notices()


async def _sync(alerts: Alerts) -> int:
    return await timesheet_api.sync_punches(alert_sender=alerts)


async def test_silent_terminal_alerts_once_and_recovers(
    hotel: Hotel, other_hotel: Hotel, terminal: TerminalJournal, clock: Clock
) -> None:
    alerts = Alerts()
    await _sync(alerts)
    terminal.fail_terminal(hotel.tenant_id, _KEY, TerminalFailure.UNREACHABLE)

    clock.at(29)
    await _sync(alerts)
    assert alerts == [] and await _notices(hotel) == []

    clock.at(31)
    await _sync(alerts)
    clock.at(40)
    await _sync(alerts)
    assert len(alerts) == 1
    assert "🔴" in alerts[0] and "ERR-CLOCK-004" in alerts[0]
    assert f"терминал «{_NAME}» не отвечает 31 мин" in alerts[0]
    assert "нет связи с терминалом" in alerts[0] and str(hotel.tenant_id) in alerts[0]
    assert await _notices(hotel) == [
        timesheet_api.TerminalNotice(timesheet_api.NoticeKind.SILENT, _NAME, _T0)
    ]
    assert await _notices(other_hotel) == []

    terminal.fail_terminal(hotel.tenant_id, _KEY, None)
    clock.at(45)
    await _sync(alerts)
    assert len(alerts) == 2 and "✅" in alerts[1] and "снова отвечает" in alerts[1]
    assert await _notices(hotel) == []


async def test_silence_counts_from_first_poll_of_a_terminal_that_never_answered(
    hotel: Hotel, terminal: TerminalJournal, clock: Clock
) -> None:
    terminal.fail_terminal(hotel.tenant_id, _KEY, TerminalFailure.AUTH_REJECTED)
    alerts = Alerts()
    await _sync(alerts)
    clock.at(30)
    await _sync(alerts)
    assert len(alerts) == 1 and "терминал отклонил пароль связи" in alerts[0]


async def test_port_failure_is_silence_of_every_terminal(
    hotel: Hotel, terminal: TerminalJournal, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal.set_clock_drift(hotel.tenant_id, _KEY, 600)
    alerts = Alerts()
    await _sync(alerts)
    assert len(alerts) == 1  # часы

    async def broken(*_args: object) -> None:
        raise ConnectionError("network is down")

    monkeypatch.setattr(terminal, "terminal_states", broken)
    clock.at(31)
    with capture_logs() as logs:
        await _sync(alerts)
    assert len(alerts) == 2 and "источник отметок не ответил" in alerts[1]
    assert any(entry["event"] == "timesheet.terminal_states_failed" for entry in logs)
    kinds = {notice.kind for notice in await _notices(hotel)}
    assert kinds == {timesheet_api.NoticeKind.SILENT, timesheet_api.NoticeKind.CLOCK_DRIFT}


async def test_cleared_log_alerts_at_once_and_is_not_silence(
    hotel: Hotel, terminal: TerminalJournal, clock: Clock
) -> None:
    alerts = Alerts()
    terminal.fail_terminal(hotel.tenant_id, _KEY, TerminalFailure.LOG_CLEARED)
    await _sync(alerts)
    clock.at(60)
    await _sync(alerts)
    assert len(alerts) == 1
    assert "ERR-CLOCK-005" in alerts[0] and f"журнал терминала «{_NAME}» очищен" in alerts[0]
    assert await _notices(hotel) == [
        timesheet_api.TerminalNotice(timesheet_api.NoticeKind.LOG_CLEARED, _NAME, _T0)
    ]

    terminal.fail_terminal(hotel.tenant_id, _KEY, None)
    await _sync(alerts)
    assert len(alerts) == 2 and "✅" in alerts[1] and "снова читается" in alerts[1]
    assert await _notices(hotel) == []


async def test_clock_drift_beyond_two_minutes(
    hotel: Hotel, terminal: TerminalJournal, clock: Clock
) -> None:
    alerts = Alerts()
    terminal.set_clock_drift(hotel.tenant_id, _KEY, terminals.MAX_CLOCK_DRIFT_SECONDS)
    await _sync(alerts)
    assert alerts == []

    terminal.set_clock_drift(hotel.tenant_id, _KEY, -190)
    await _sync(alerts)
    terminal.set_clock_drift(hotel.tenant_id, _KEY, None)  # опрос без часов прежнее не стирает
    await _sync(alerts)
    assert len(alerts) == 1
    assert "ERR-CLOCK-006" in alerts[0] and "расходятся с сервером на 3 мин" in alerts[0]
    assert await _notices(hotel) == [
        timesheet_api.TerminalNotice(timesheet_api.NoticeKind.CLOCK_DRIFT, _NAME, _T0, -190)
    ]

    terminal.set_clock_drift(hotel.tenant_id, _KEY, 5)
    await _sync(alerts)
    assert len(alerts) == 2 and "снова верны" in alerts[1]
    assert await _notices(hotel) == []


async def test_removed_terminal_is_forgotten(
    hotel: Hotel, terminal: TerminalJournal, clock: Clock
) -> None:
    terminal.fail_terminal(hotel.tenant_id, _KEY, TerminalFailure.UNREACHABLE)
    await _sync(Alerts())
    clock.at(31)
    await _sync(Alerts())
    assert await _notices(hotel) != []

    terminal.remove_terminal(hotel.tenant_id, _KEY)
    await _sync(Alerts())
    assert await _notices(hotel) == []
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert list(await session.scalars(select(TimesheetTerminal))) == []


def _punch(minutes: int) -> ClockPunch:
    return ClockPunch(
        terminal_key=_KEY,
        clock_user_id="17",
        punched_at=_T0 + timedelta(minutes=minutes),
        direction=ClockDirection.IN,
    )


async def test_unknown_cursor_is_reset_and_log_reread(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    """Журнал очищен: курсор не признан — читать с начала, сказать команде и ведущему один раз."""
    fake_time_clock.publish(hotel.tenant_id, [_punch(0), _punch(1), _punch(2)])
    alerts = Alerts()
    assert await _sync(alerts) == 3
    fake_time_clock.clear_journal(hotel.tenant_id)
    fake_time_clock.publish(hotel.tenant_id, [_punch(1), _punch(60)])

    with capture_logs() as logs:
        assert await _sync(alerts) == 1
    assert await _sync(alerts) == 0
    assert len(alerts) == 1 and "ERR-CLOCK-005" in alerts[0]
    assert "источник не признал курсор" in alerts[0]
    assert [
        entry["error_code"] for entry in logs if entry["event"] == "timesheet.cursor_reset"
    ] == ["ERR-CLOCK-005"]
    notices = await _notices(hotel)
    assert [(notice.kind, notice.terminal_name) for notice in notices] == [
        (timesheet_api.NoticeKind.LOG_CLEARED, None)
    ]

    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            state = await session.get(TimesheetSyncState, hotel.tenant_id)
            assert state is not None and state.log_reset_at is not None
            state.log_reset_at -= terminals.LOG_RESET_NOTICE
    assert await _notices(hotel) == []


async def test_failed_alert_does_not_stop_sync(hotel: Hotel, terminal: TerminalJournal) -> None:
    async def broken_sender(_text: str) -> None:
        raise ConnectionError("telegram is down")

    terminal.set_clock_drift(hotel.tenant_id, _KEY, 600)
    terminal.publish(hotel.tenant_id, [_punch(0)])
    with capture_logs() as logs:
        assert await timesheet_api.sync_punches(alert_sender=broken_sender) == 1
    assert [
        entry["error_code"] for entry in logs if entry["event"] == "timesheet.alert_failed"
    ] == ["ERR-CLOCK-006"]


async def test_sync_age_metric_covers_enabled_hotels(
    hotel: Hotel, other_hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await configure(other_hotel.tenant_id, enabled=False)
    await timesheet_api.sync_punches()

    await timesheet_api.refresh_sync_age_metrics()

    samples = {
        sample.labels["tenant_id"]: sample.value
        for metric in metrics.time_clock_sync_age_seconds.collect()
        for sample in metric.samples
    }
    assert set(samples) == {str(hotel.tenant_id)}
    assert 0 <= samples[str(hotel.tenant_id)] < 60
