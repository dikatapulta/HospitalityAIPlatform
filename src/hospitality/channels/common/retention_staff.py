"""Обезличивание стёртых учёток (spec 0105, issue #964) — шаги прохода ретеншна.

Шаг отеля (`retention_steps.enforce_tenant`): `due_erased_staff` находит учётки, стёртые
раньше срока отеля (`TenantConfig.erased_staff_retention_days`), а шаги `snapshot_steps` — по
одному на владельца таблицы, каждый в своём `try` прохода — обнуляют их имена; стёртым только в
этом отеле (#162) шаг `hotel_logins` освобождает и логин этого отеля. Шаг учётки
(`retention.py`, после обхода всех отелей): `anonymize_erased_accounts` — имя «Бывший
сотрудник» и логин вне формата, когда учётку не держит ни один её отель: срок там истёк и нет
отправленной записки с её участием (§2.3). Конфиг отеля не читается — срок неизвестен, и
короче него не стираем (канон `memos/retention.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timedelta

from hospitality.modules.documents import api as documents_api
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.housekeeping import api as housekeeping_api
from hospitality.modules.memos import api as memos_api
from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.table_booking import api as table_booking_api
from hospitality.platform import staff_erasure
from hospitality.platform.config import MIN_ERASED_STAFF_RETENTION_DAYS, load_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

type SnapshotStep = Callable[[Collection[uuid.UUID]], Awaitable[int]]


def snapshot_steps() -> tuple[tuple[str, SnapshotStep], ...]:
    """Шаги отеля по владельцам таблиц; собираются при вызове — тесты подменяют функции API."""
    return (
        ("requests", requests_api.clear_erased_staff_names),
        ("housekeeping", housekeeping_api.clear_erased_staff_names),
        ("table_bookings", table_booking_api.clear_erased_staff_names),
        ("documents", documents_api.clear_erased_staff_names),
        ("complaints", feedback_api.clear_erased_staff_names),
        ("staff_records", staff_erasure.clear_erased_staff_records),
        ("hotel_logins", staff_erasure.release_hotel_logins),
        ("mentor", mentor_api.delete_erased_staff_learning),
    )


async def _retention_days(tenant_id: uuid.UUID) -> int | None:
    try:
        async with platform_session_scope() as session:
            return (await load_tenant_config(session, tenant_id)).erased_staff_retention_days
    except AppError as exc:
        logger.warning(
            "erased_staff_config_unavailable", tenant_id=str(tenant_id), error_code=exc.code
        )
        return None


async def due_erased_staff(tenant_id: uuid.UUID, now: datetime) -> tuple[uuid.UUID, ...]:
    """Учётки отеля, стёртые раньше его срока. Конфиг читается, только если есть стёртые
    раньше самого короткого допустимого срока: иначе отель без стёртых платил бы чтением."""
    shortest = now - timedelta(days=MIN_ERASED_STAFF_RETENTION_DAYS)
    if not await staff_erasure.erased_members(tenant_id, erased_before=shortest):
        return ()
    days = await _retention_days(tenant_id)
    if days is None:
        return ()
    return tuple(
        await staff_erasure.erased_members(tenant_id, erased_before=now - timedelta(days=days))
    )


async def _released_everywhere(
    account: staff_erasure.PendingAccount,
    now: datetime,
    days_by_tenant: dict[uuid.UUID, int | None],
) -> bool:
    if account.active_somewhere:
        return False
    for tenant_id in account.tenant_ids:
        if tenant_id not in days_by_tenant:
            days_by_tenant[tenant_id] = await _retention_days(tenant_id)
        days = days_by_tenant[tenant_id]
        if days is None or account.erased_at >= now - timedelta(days=days):
            return False
        with tenant_context(tenant_id):
            if await memos_api.staff_held_by_memos([account.user_id]):
                return False
    return True


async def anonymize_erased_accounts(now: datetime) -> int:
    """Обезличить учётки, которые не держит ни один отель (§2.3); вернуть их число."""
    days_by_tenant: dict[uuid.UUID, int | None] = {}
    ready = [
        account.user_id
        for account in await staff_erasure.pending_accounts()
        if await _released_everywhere(account, now, days_by_tenant)
    ]
    return await staff_erasure.anonymize_accounts(ready) if ready else 0
