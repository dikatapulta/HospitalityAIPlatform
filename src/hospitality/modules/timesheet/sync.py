"""Синхронизация отметок с источником — шаг воркера (spec 0096 §3).

Раз в `worker_timesheet_sync_interval_seconds` (5 минут) воркер зовёт `sync_punches`.
Механика — канон `guests/pms_sync.py`: тенанты — платформенной сессией, работа — в
`tenant_context` каждого (P-4), сбой одного отеля не останавливает остальных
(ERR-CLOCK-001). Синхронизация идёт только у отеля с `TenantConfig.timesheet_enabled`.

Пачка из порта вставляется `ON CONFLICT DO NOTHING` по ключу «терминал, номер, время», и
курсор сохраняется той же транзакцией: оборванный проход повторит пачку целиком, а не
потеряет её и не задвоит (P-8). Источник опрашивается вне транзакции — медленный терминал
не держит строку состояния. Пересчёт задетых дней — задача #1476.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Final

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.models import PunchSource, TimesheetPunch, TimesheetSyncState
from hospitality.platform.config import list_configured_tenant_ids, load_tenant_config
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_time_clock_sync, record_timesheet_punches_ingested
from hospitality.shared.ports.time_clock import ClockPunch, get_time_clock
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8; spec 0096 §8).
ERR_CLOCK_SYNC_FAILED: Final = "ERR-CLOCK-001"

# Пачек за проход у одного отеля — не больше: первый проход после долгого простоя не держит
# воркер, остаток заберёт следующий через 5 минут.
MAX_BATCHES_PER_PASS: Final = 20


async def sync_punches() -> int:
    """Один проход по всем отелям с табелем; вернуть число новых отметок."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        inserted = 0
        for tenant_id in tenant_ids:
            try:
                synced = await _sync_tenant(tenant_id)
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
    session: AsyncSession, punches: Sequence[ClockPunch], source: PunchSource
) -> int:
    """Вставить отметки в открытую транзакцию тенанта; вернуть число новых (повторы — мимо).

    Метрику новых отметок пишет вызывающий после коммита — иначе откат её завысил бы.
    """
    if not punches:
        return 0
    tenant_id, now = current_tenant_id(), utc_now()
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
        for punch in punches
    ]
    inserted = (
        await session.scalars(
            insert(TimesheetPunch)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "terminal_key", "clock_user_id", "punched_at"]
            )
            .returning(TimesheetPunch.id)
        )
    ).all()
    return len(inserted)


async def _sync_tenant(tenant_id: uuid.UUID) -> int | None:
    """Синхронизация одного отеля; None — табель у отеля выключен или конфиг не читается."""
    with structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)):
        if not await _timesheet_enabled(tenant_id):
            return None
        with tenant_context(tenant_id):
            async with session_scope() as session:
                cursor = await session.scalar(
                    select(TimesheetSyncState.cursor).where(
                        TimesheetSyncState.tenant_id == tenant_id
                    )
                )
            fetched = inserted = 0
            for _ in range(MAX_BATCHES_PER_PASS):
                batch = await get_time_clock().fetch_punches(tenant_id, cursor=cursor)
                async with session_scope() as session:
                    new = await ingest_punches(session, batch.punches, PunchSource.SYNC)
                    await _save_cursor(session, batch.cursor)
                if new:
                    record_timesheet_punches_ingested(PunchSource.SYNC.value, new)
                inserted += new
                fetched += len(batch.punches)
                if not batch.punches or batch.cursor == cursor:
                    break
                cursor = batch.cursor
            logger.info("timesheet.punches_synced", fetched=fetched, inserted=inserted)
            return inserted


async def _save_cursor(session: AsyncSession, cursor: str | None) -> None:
    now = utc_now()
    await session.execute(
        insert(TimesheetSyncState)
        .values(tenant_id=current_tenant_id(), cursor=cursor, last_synced_at=now)
        .on_conflict_do_update(
            index_elements=["tenant_id"], set_={"cursor": cursor, "last_synced_at": now}
        )
    )


async def _timesheet_enabled(tenant_id: uuid.UUID) -> bool:
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError as error:
        # Дрейф схемы конфига или гонка с удалением тенанта: отель пропускаем.
        logger.warning("timesheet.sync_config_unavailable", error_code=error.code)
        return False
    return config.timesheet_enabled
