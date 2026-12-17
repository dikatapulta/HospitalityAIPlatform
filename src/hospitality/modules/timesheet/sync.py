"""Синхронизация отметок с источником — шаг воркера (spec 0096 §3).

Раз в `worker_timesheet_sync_interval_seconds` (5 минут) воркер зовёт `sync_punches`.
Механика — канон `guests/pms_sync.py`: тенанты — платформенной сессией, работа — в
`tenant_context` каждого (P-4), сбой одного отеля не останавливает остальных
(ERR-CLOCK-001). Синхронизация идёт только у отеля с `TenantConfig.timesheet_enabled`.

Проход отеля начинается с опроса терминалов (`terminals.py`, #1481): молчание терминала
копится и тогда, когда забор отметок за ним падает. Пачка из порта вставляется
`ON CONFLICT DO NOTHING` по ключу «терминал, номер, время», и курсор сохраняется той же
транзакцией: оборванный проход повторит пачку целиком, а не потеряет её и не задвоит (P-8).
Курсор, который источник не признал (`UnknownCursorError` — журнал очищен), сбрасывается:
журнал читается с начала, повторы мимо (ERR-CLOCK-005). Источник опрашивается вне
транзакции — медленный терминал не держит строку состояния. Дни вокруг новых отметок
пересчитываются той же транзакцией, а в конце прохода — последние семь дней у всех
работников отеля (`days.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Final

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.days import recalculate_for_punches, settle_recent_days
from hospitality.modules.timesheet.models import PunchSource, TimesheetPunch, TimesheetSyncState
from hospitality.modules.timesheet.terminals import report_log_reset, watch_terminals
from hospitality.platform.config import (
    TenantConfig,
    list_configured_tenant_ids,
    load_tenant_config,
)
from hospitality.shared.alerting import AlertSender
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import (
    record_time_clock_sync,
    record_timesheet_punches_ingested,
    set_time_clock_sync_ages,
)
from hospitality.shared.ports.time_clock import (
    ClockBatch,
    ClockPunch,
    UnknownCursorError,
    get_time_clock,
)
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8; spec 0096 §8).
ERR_CLOCK_SYNC_FAILED: Final = "ERR-CLOCK-001"

# Пачек за проход у одного отеля — не больше: первый проход после долгого простоя не держит
# воркер, остаток заберёт следующий через 5 минут.
MAX_BATCHES_PER_PASS: Final = 20
# Отметок в одной вставке: 8 параметров на строку, предел asyncpg — 32 767; файл выгрузки
# за месяц — десятки тысяч отметок.
INSERT_CHUNK: Final = 1000


async def sync_punches(*, alert_sender: AlertSender | None = None) -> int:
    """Один проход по всем отелям с табелем; вернуть число новых отметок.

    `alert_sender` — тракт алертов команды о терминалах (канон `guests.sync_stays_from_pms`);
    `None` — эпизоды и плашки ведутся, сообщений нет.
    """
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        inserted = 0
        for tenant_id in tenant_ids:
            try:
                synced = await _sync_tenant(tenant_id, alert_sender)
            except Exception:
                # Молчащий терминал или мигнувшая БД одного отеля не отменяют остальных.
                record_time_clock_sync("failed")
                logger.error(
                    "timesheet.sync_failed",
                    error_code=ERR_CLOCK_SYNC_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
                continue
            if synced is not None:
                record_time_clock_sync("ok")
                inserted += synced
        return inserted


async def ingest_punches(
    session: AsyncSession, punches: Sequence[ClockPunch], source: PunchSource, config: TenantConfig
) -> int:
    """Вставить отметки в открытую транзакцию тенанта и пересчитать дни вокруг новых; вернуть
    число новых (повторы — мимо).

    Метрику новых отметок пишет вызывающий после коммита — иначе откат её завысил бы.
    """
    if not punches:
        return 0
    tenant_id, now = current_tenant_id(), utc_now()
    inserted: list[tuple[str, datetime]] = []
    for start in range(0, len(punches), INSERT_CHUNK):
        rows = [
            {
                "id": uuid.uuid4(),
                "tenant_id": tenant_id,
                "terminal_key": punch.terminal_key,
                "clock_user_id": punch.clock_user_id,
                "punched_at": punch.punched_at,
                "direction": punch.direction,
                "source": source,
                "received_at": now,
            }
            for punch in punches[start : start + INSERT_CHUNK]
        ]
        result = await session.execute(
            insert(TimesheetPunch)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "terminal_key", "clock_user_id", "punched_at"]
            )
            .returning(TimesheetPunch.clock_user_id, TimesheetPunch.punched_at)
        )
        inserted.extend((number, moment) for number, moment in result)
    await recalculate_for_punches(session, inserted, config)
    return len(inserted)


async def _sync_tenant(tenant_id: uuid.UUID, alert_sender: AlertSender | None) -> int | None:
    """Синхронизация одного отеля; None — табель у отеля выключен или конфиг не читается."""
    with structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)):
        config = await _enabled_config(tenant_id)
        if config is None:
            return None
        with tenant_context(tenant_id):
            await watch_terminals(tenant_id, config, alert_sender)
            async with session_scope() as session:
                cursor = await session.scalar(
                    select(TimesheetSyncState.cursor).where(
                        TimesheetSyncState.tenant_id == tenant_id
                    )
                )
            fetched = inserted = 0
            for _ in range(MAX_BATCHES_PER_PASS):
                batch = await _fetch(tenant_id, cursor, alert_sender)
                async with session_scope() as session:
                    new = await ingest_punches(session, batch.punches, PunchSource.SYNC, config)
                    await _save_cursor(session, batch.cursor)
                if new:
                    record_timesheet_punches_ingested(PunchSource.SYNC.value, new)
                inserted += new
                fetched += len(batch.punches)
                if not batch.punches or batch.cursor == cursor:
                    break
                cursor = batch.cursor
            async with session_scope() as session:
                settled = await settle_recent_days(session, config)
            logger.info(
                "timesheet.punches_synced", fetched=fetched, inserted=inserted, days_settled=settled
            )
            return inserted


async def _fetch(
    tenant_id: uuid.UUID, cursor: str | None, alert_sender: AlertSender | None
) -> ClockBatch:
    """Пачка после курсора; курсор не признан — сбросить его и читать журнал с начала."""
    try:
        return await get_time_clock().fetch_punches(tenant_id, cursor=cursor)
    except UnknownCursorError:
        if cursor is None:
            raise
    async with session_scope() as session:
        await session.execute(
            insert(TimesheetSyncState)
            .values(tenant_id=current_tenant_id(), cursor=None, log_reset_at=utc_now())
            .on_conflict_do_update(
                index_elements=["tenant_id"], set_={"cursor": None, "log_reset_at": utc_now()}
            )
        )
    await report_log_reset(tenant_id, alert_sender)
    return await get_time_clock().fetch_punches(tenant_id, cursor=None)


async def _save_cursor(session: AsyncSession, cursor: str | None) -> None:
    now = utc_now()
    await session.execute(
        insert(TimesheetSyncState)
        .values(tenant_id=current_tenant_id(), cursor=cursor, last_synced_at=now)
        .on_conflict_do_update(
            index_elements=["tenant_id"], set_={"cursor": cursor, "last_synced_at": now}
        )
    )


async def _enabled_config(tenant_id: uuid.UUID) -> TenantConfig | None:
    """Конфиг отеля с включённым табелем; выключен или не читается — None."""
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError as error:
        # Дрейф схемы конфига или гонка с удалением тенанта: отель пропускаем.
        logger.warning("timesheet.sync_config_unavailable", error_code=error.code)
        return None
    return config if config.timesheet_enabled else None


async def refresh_sync_age_metrics() -> None:
    """Секунды с последней удачной синхронизации отелей с табелем — в `/metrics` (spec 0096 §8).

    Обновлятор scrape: подключает `app.py` (`register_scrape_refresher`). Отель с выключенным
    табелем или без синхронизаций в выдаче не появляется.
    """
    async with platform_session_scope() as session:
        tenant_ids = await list_configured_tenant_ids(session)
    now = utc_now()
    ages: dict[str, float] = {}
    for tenant_id in tenant_ids:
        if await _enabled_config(tenant_id) is None:
            continue
        with tenant_context(tenant_id):
            async with session_scope() as session:
                synced_at = await session.scalar(select(TimesheetSyncState.last_synced_at))
        if synced_at is not None:
            ages[str(tenant_id)] = (now - synced_at).total_seconds()
    set_time_clock_sync_ages(ages)
