"""Свежесть отчёта заездов (spec 0101 §7): алерт, полоса кабинета, возраст отчёта.

Порог один на алерт и полосу — три интервала отчёта отеля
(`prearrival.arrivals_interval_minutes`), как у снимка «в доме» (spec 0058 §2.6). Эпизод
считает прогон сверки заездов (`sync.py`) по `taken_at` отчёта из порта и помнит в
`prearrival_sync_state.stale_alerted_at`: алерт ERR-PREARRIVAL-004 — на входе, ✅ — на выходе.
Отчётов ещё не было — ни алерта, ни полосы: IT ещё не настроил задачу.

Полоса «Заезды из Opera не обновлялись…» — только у отеля со ссылками заезда (этап 2а): до
него ресепшен листков по брони не печатает, и совет «печатайте листок из карточки» ему ни к
чему. Алерт идёт и раньше — на этапе замера доли совпадений (§7) остановка отчёта портит замер.
Полоса читает эпизод из той же строки, а не порт: странице не нужен файл с почтой гостя.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Final

import structlog

from hospitality.modules.prearrival.models import PrearrivalSyncState
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.shared.alerting import NO_CORRELATION_ID, AlertSender, format_alert
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.pms import PmsArrivals
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_REPORT_STALE = "ERR-PREARRIVAL-004"

# Отчёт «устарел» после стольких интервалов отчёта отеля (§7).
STALE_INTERVALS: Final = 3


def arrivals_stale_after(interval_minutes: int) -> timedelta:
    """Возраст отчёта заездов, после которого он устарел: три интервала отчёта."""
    return timedelta(minutes=STALE_INTERVALS * interval_minutes)


async def arrivals_report_stale_since() -> datetime | None:
    """Для полосы кабинета: с какого момента заезды не обновлялись; None — полосы нет.

    Текущий отель (внутри `tenant_context`). Момент — когда сверка последний раз применила
    свежий отчёт. None — эпизода «устарел» нет, у отеля нет Opera или ссылок заезда, конфиг
    не читается.
    """
    tenant_id = current_tenant_id()
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError:
        return None
    if config.pms_source != "opera_report" or not config.prearrival.links_enabled:
        return None
    async with session_scope() as session:
        state = await session.get(PrearrivalSyncState, tenant_id)
    if state is None or state.stale_alerted_at is None:
        return None
    return state.last_applied_at or state.stale_alerted_at


async def watch_arrivals_freshness(
    tenant_id: uuid.UUID,
    arrivals: PmsArrivals,
    config: TenantConfig,
    alert_sender: AlertSender | None,
    *,
    now: datetime,
) -> None:
    """Эпизод «отчёт заездов устарел»: алерт на входе, «снова приходит» — на выходе."""
    interval = config.prearrival.arrivals_interval_minutes
    age = now - arrivals.taken_at
    stale = age > arrivals_stale_after(interval)
    async with session_scope() as session:
        state = await session.get(PrearrivalSyncState, tenant_id)
        if state is None:
            state = PrearrivalSyncState(tenant_id=tenant_id)
            session.add(state)
        if stale == (state.stale_alerted_at is not None):
            return
        state.stale_alerted_at = now if stale else None
    minutes = int(age.total_seconds() // 60)
    if stale:
        logger.warning(
            "prearrival_report_stale", error_code=ERR_PREARRIVAL_REPORT_STALE, age_minutes=minutes
        )
        title = "отчёт заездов из Opera не обновляется"
        detail = (
            f"последний файл — {minutes} мин назад, отель шлёт раз в {interval} мин; "
            "новые брони не становятся приглашениями к заезду"
        )
    else:
        logger.info("prearrival_report_fresh_again", age_minutes=minutes)
        title, detail = (
            "отчёт заездов из Opera снова приходит",
            f"свежий файл — {minutes} мин назад",
        )
    await _alert(alert_sender, tenant_id, title=title, detail=detail, emoji="🔴" if stale else "✅")


async def _alert(
    alert_sender: AlertSender | None,
    tenant_id: uuid.UUID,
    *,
    title: str,
    detail: str,
    emoji: str,
) -> None:
    """Сообщение в канал команды (канон `guests.pms_sync`); не ушло — ERROR, сверка идёт дальше."""
    if alert_sender is None:
        return
    settings = get_settings()
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    text = format_alert(
        error_code=ERR_PREARRIVAL_REPORT_STALE,
        title=title,
        detail=detail,
        environment=settings.sentry_environment,
        runbook_url=settings.alert_runbook_url,
        emoji=emoji,
        tenant=str(tenant_id),
        correlation_id=str(correlation_id or NO_CORRELATION_ID),
    )
    try:
        await alert_sender(text)
    except Exception:
        logger.error(
            "prearrival_alert_failed", error_code=ERR_PREARRIVAL_REPORT_STALE, exc_info=True
        )
