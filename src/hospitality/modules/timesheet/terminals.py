"""Наблюдение за терминалами отеля — шаг прохода синхронизации (spec 0096 §8; #1481).

Каждый проход `sync.py` сначала спрашивает у порта состояние терминалов (`terminal_states`) и
пишет его в `timesheet_terminals`, затем забирает отметки: молчащий терминал часто роняет и
забор, а его молчание обязано остаться видно. Три эпизода — канон
`guests/pms_sync._watch_freshness`: сообщение команде на входе и ✅ на выходе, начало эпизода —
в строке терминала той же транзакцией, поэтому повторный проход не повторяет алерт.

- **Молчит** (ERR-CLOCK-004): терминал не отвечает дольше `TimesheetConfig.silence_minutes`
  с последнего ответа. Порт не ответил вовсе — не отвечают все терминалы отеля.
- **Журнал очищен** (ERR-CLOCK-005): адаптер говорит `LOG_CLEARED` о терминале — или не
  признал курсор отеля (`UnknownCursorError`, сброс курсора в `sync.py`).
- **Часы расходятся** (ERR-CLOCK-006): часы терминала дальше `MAX_CLOCK_DRIFT_SECONDS` от сервера.

Плашки ведущему табель — `list_terminal_notices`: кабинет читает строки и терминал не опрашивает.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.models import TimesheetSyncState
from hospitality.modules.timesheet.terminal_models import TimesheetTerminal
from hospitality.platform.config import TenantConfig
from hospitality.shared.alerting import NO_CORRELATION_ID, AlertSender, format_alert
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.humanize import duration_label_ru
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.time_clock import TerminalFailure, TerminalState, get_time_clock

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8; spec 0096 §8).
ERR_CLOCK_UNREACHABLE: Final = "ERR-CLOCK-001"
ERR_CLOCK_SILENT: Final = "ERR-CLOCK-004"
ERR_CLOCK_LOG_CLEARED: Final = "ERR-CLOCK-005"
ERR_CLOCK_DRIFT: Final = "ERR-CLOCK-006"

# Часы терминала дальше от сервера — алерт и плашка (spec 0096 §8: «больше 2 минут»).
MAX_CLOCK_DRIFT_SECONDS: Final = 120
# Плашка «журнал начат заново» — неделю: в пробный месяц сверка с программой терминалов раз
# в неделю (spec 0096 §8), и следующая сверка эту неделю покроет.
LOG_RESET_NOTICE: Final = timedelta(days=7)

_FAILURE_TEXT: Final = {
    TerminalFailure.UNREACHABLE: "нет связи с терминалом",
    TerminalFailure.AUTH_REJECTED: "терминал отклонил пароль связи",
    TerminalFailure.LOG_UNREADABLE: "журнал терминала не читается",
}
_NO_ANSWER: Final = "источник отметок не ответил"


class NoticeKind(enum.StrEnum):
    SILENT = "silent"
    LOG_CLEARED = "log_cleared"
    CLOCK_DRIFT = "clock_drift"


@dataclass(frozen=True)
class TerminalNotice:
    """Плашка ведущему табель. `terminal_name` `None` — журнал отеля целиком (сброс курсора)."""

    kind: NoticeKind
    terminal_name: str | None
    since: datetime
    drift_seconds: int | None = None


@dataclass(frozen=True)
class _Alert:
    error_code: str
    title: str
    detail: str
    emoji: str


async def watch_terminals(
    tenant_id: uuid.UUID, config: TenantConfig, alert_sender: AlertSender | None
) -> None:
    """Опросить терминалы отеля, обновить их строки и сказать команде о сменах эпизодов.

    Зовётся внутри `tenant_context` отеля. Сбой порта — WARNING и «не отвечают все»: забор
    отметок за ним, скорее всего, упадёт тоже, а молчание должно копиться.
    """
    try:
        states: tuple[TerminalState, ...] | None = await get_time_clock().terminal_states(tenant_id)
    except Exception:
        logger.warning("timesheet.terminal_states_failed", error_code=ERR_CLOCK_UNREACHABLE)
        states = None
    silence = timedelta(minutes=config.timesheet.silence_minutes)
    now = utc_now()
    alerts: list[_Alert] = []
    async with session_scope() as session:
        rows = await _merge(session, states, now)
        for row in rows:
            alerts.extend(_episodes(row, now, silence, polled=states is not None))
    for alert in alerts:
        await _send(alert_sender, tenant_id, alert)


async def _merge(
    session: AsyncSession, states: tuple[TerminalState, ...] | None, now: datetime
) -> list[TimesheetTerminal]:
    """Строки терминалов после опроса; терминал, которого порт больше не называет, — забыт."""
    rows = {row.terminal_key: row for row in await session.scalars(select(TimesheetTerminal))}
    if states is None:
        for row in rows.values():
            row.responding, row.failure, row.checked_at = False, None, now
        return list(rows.values())
    reported = {state.key: state for state in states}
    gone = sorted(rows.keys() - reported.keys())
    if gone:
        await session.execute(
            delete(TimesheetTerminal).where(TimesheetTerminal.terminal_key.in_(gone))
        )
        logger.info("timesheet.terminals_removed", count=len(gone))
    merged = []
    for key, state in reported.items():
        known = rows.get(key)
        row = known or TimesheetTerminal(terminal_key=key, first_seen_at=now)
        if known is None:
            session.add(row)
        row.name, row.responding, row.checked_at = state.name, state.responding, now
        row.failure = state.failure.value if state.failure is not None else None
        if state.responding:
            row.last_seen_at = now
        if state.clock_drift_seconds is not None:
            row.clock_drift_seconds = state.clock_drift_seconds
        merged.append(row)
    return merged


def _episodes(
    row: TimesheetTerminal, now: datetime, silence: timedelta, *, polled: bool
) -> list[_Alert]:
    """Сменить эпизоды строки по её новому состоянию; вернуть сообщения о входах и выходах.

    Порт не ответил (`polled=False`) — копится только молчание: о журнале и часах терминала
    такой опрос ничего не говорит.
    """
    name = row.name
    alerts = []
    cleared = row.failure == TerminalFailure.LOG_CLEARED
    quiet_for = now - (row.last_seen_at or row.first_seen_at)
    silent = not row.responding and not cleared and quiet_for >= silence
    if silent and row.silent_alerted_at is None:
        row.silent_alerted_at = now
        reason = _FAILURE_TEXT.get(TerminalFailure(row.failure)) if row.failure else None
        logger.warning(
            "timesheet.terminal_silent", error_code=ERR_CLOCK_SILENT, failure=row.failure
        )
        alerts.append(
            _Alert(
                ERR_CLOCK_SILENT,
                f"терминал «{name}» не отвечает {_duration(quiet_for)}",
                f"{reason or _NO_ANSWER}. Отметки, сделанные на нём, придут, когда связь "
                "вернётся; ведущий табель видит плашку",
                "🔴",
            )
        )
    elif row.responding and row.silent_alerted_at is not None:
        alerts.append(
            _Alert(
                ERR_CLOCK_SILENT,
                f"терминал «{name}» снова отвечает",
                "отметки за время молчания придут следующими проходами",
                "✅",
            )
        )
        row.silent_alerted_at = None
    if not polled:
        return alerts
    if cleared and row.log_cleared_at is None:
        row.log_cleared_at = now
        logger.warning("timesheet.terminal_log_cleared", error_code=ERR_CLOCK_LOG_CLEARED)
        alerts.append(_log_cleared_alert(name))
    elif not cleared and row.log_cleared_at is not None:
        row.log_cleared_at = None
        alerts.append(
            _Alert(ERR_CLOCK_LOG_CLEARED, f"журнал терминала «{name}» снова читается", "", "✅")
        )
    drift = row.clock_drift_seconds
    drifted = drift is not None and abs(drift) > MAX_CLOCK_DRIFT_SECONDS
    if drifted and row.drift_alerted_at is None:
        row.drift_alerted_at = now
        logger.warning("timesheet.terminal_clock_drift", error_code=ERR_CLOCK_DRIFT, drift=drift)
        alerts.append(
            _Alert(
                ERR_CLOCK_DRIFT,
                f"часы терминала «{name}» расходятся с сервером на {drift_text(drift or 0)}",
                "время отметок с него сдвинуто на столько же; выставить время на терминале — "
                "IT отеля или подрядчик",
                "🔴",
            )
        )
    elif not drifted and drift is not None and row.drift_alerted_at is not None:
        row.drift_alerted_at = None
        alerts.append(_Alert(ERR_CLOCK_DRIFT, f"часы терминала «{name}» снова верны", "", "✅"))
    return alerts


def _log_cleared_alert(name: str | None) -> _Alert:
    title = f"журнал терминала «{name}» очищен" if name else "источник не признал курсор отметок"
    return _Alert(
        ERR_CLOCK_LOG_CLEARED,
        title,
        "журнал читается с начала, повторы не задвоятся; отметки, которых в журнале уже нет, "
        "могли пропасть — ведущему табель нужна сверка с программой терминалов",
        "🔴",
    )


async def report_log_reset(tenant_id: uuid.UUID, alert_sender: AlertSender | None) -> None:
    """Курсор отеля сброшен (`sync.py`): WARNING и сообщение команде."""
    logger.warning("timesheet.cursor_reset", error_code=ERR_CLOCK_LOG_CLEARED)
    await _send(alert_sender, tenant_id, _log_cleared_alert(None))


async def _send(alert_sender: AlertSender | None, tenant_id: uuid.UUID, alert: _Alert) -> None:
    """Сообщение в канал команды; не ушло — ERROR в лог (Sentry), проход идёт дальше."""
    if alert_sender is None:
        return
    settings = get_settings()
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    text = format_alert(
        error_code=alert.error_code,
        title=alert.title,
        detail=alert.detail or "ведущий табель больше не видит плашку",
        environment=settings.sentry_environment,
        runbook_url=settings.alert_runbook_url,
        emoji=alert.emoji,
        tenant=str(tenant_id),
        correlation_id=str(correlation_id or NO_CORRELATION_ID),
    )
    try:
        await alert_sender(text)
    except Exception:
        logger.error("timesheet.alert_failed", error_code=alert.error_code, exc_info=True)


async def list_terminal_notices() -> list[TerminalNotice]:
    """Плашки отеля из контекста: идущие эпизоды терминалов и недавний сброс курсора."""
    notices = []
    async with session_scope() as session:
        rows = list(
            await session.scalars(select(TimesheetTerminal).order_by(TimesheetTerminal.name))
        )
        reset_at = await session.scalar(select(TimesheetSyncState.log_reset_at))
    now = utc_now()
    if reset_at is not None and now - reset_at < LOG_RESET_NOTICE:
        notices.append(TerminalNotice(NoticeKind.LOG_CLEARED, None, reset_at))
    for row in rows:
        if row.silent_alerted_at is not None:
            since = row.last_seen_at or row.first_seen_at
            notices.append(TerminalNotice(NoticeKind.SILENT, row.name, since))
        if row.log_cleared_at is not None:
            notices.append(TerminalNotice(NoticeKind.LOG_CLEARED, row.name, row.log_cleared_at))
        if row.drift_alerted_at is not None:
            notices.append(
                TerminalNotice(
                    NoticeKind.CLOCK_DRIFT, row.name, row.drift_alerted_at, row.clock_drift_seconds
                )
            )
    return notices


def drift_text(seconds: int) -> str:
    """«3 мин» или «40 сек» — насколько разошлись часы, без знака."""
    return duration_label_ru(abs(seconds))


def _duration(span: timedelta) -> str:
    return duration_label_ru(int(span.total_seconds()))
