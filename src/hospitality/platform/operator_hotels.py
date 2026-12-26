"""Панель оператора: список отелей платформы и код отеля (spec 0097 §3, §4).

Только платформенная таблица `tenants`: название, код, дата подключения и завершён ли
онбординг (`tenants.config IS NULL` — «Подключение не завершено», §6 FOUNDATION).
Код нового отеля — формат `HOTEL_CODE_PATTERN` и не сегмент путей кабинета и гостя
(`RESERVED_HOTEL_CODES`); отказ мастера — ERR-PLATFORM-016.
Запросов к тенантным таблицам здесь нет. Для чек-листа «До первого гостя» (§6) — число
людей по службам из платформенной `tenant_memberships` (`staff_by_service`): только числа,
имён в ответе нет. Дата — по поясу отеля из его конфига (FOUNDATION §9); у отеля без
конфига пояса нет, и дату он не показывает.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, tzinfo
from typing import Final

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.config import (
    TENANT_CONFIG_INVALID_ERROR_CODE,
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    load_tenant_config,
)
from hospitality.platform.models import (
    MembershipStatus,
    Tenant,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Код отеля, который заводит мастер (spec 0097 §4): он стоит в адресах `/staff/<код>/…`
# и `/g/<код>/…`, в QR и в памяти персонала. У команды формат свободнее — её отели
# уже подключены, и панель их показывает как есть.
HOTEL_CODE_PATTERN: Final = re.compile(r"[a-z][a-z0-9-]{2,29}")
# Неизменяемые сегменты путей `/staff/…` и `/g/…`: отель с таким кодом отрезал бы
# себе вход, приглашения или статику. Полноту стережёт тест по маршрутам приложения
# (`staff_portal/tests/test_operator_form.py`). `new` — сегмент самой панели: чек-лист
# `/operator/hotels/<код>` отеля с кодом `new` закрыл бы мастер `/operator/hotels/new`.
RESERVED_HOTEL_CODES: Final = frozenset({"invite", "login", "logout", "new", "reset", "static"})
# Мастер отказал коду: не того формата, сегмент путей (422) или уже занят (409).
ERR_PLATFORM_HOTEL_CODE_REJECTED: Final = "ERR-PLATFORM-016"


class OperatorHotel(BaseModel):
    """Строка списка отелей; `connected_on` — None, пока подключение не завершено."""

    tenant_id: uuid.UUID
    slug: str
    name: str
    connected_on: date | None


async def list_hotels() -> list[OperatorHotel]:
    """Все отели платформы в порядке подключения."""
    hotels: list[OperatorHotel] = []
    async with platform_session_scope() as session:
        rows = (
            await session.execute(
                select(Tenant.id, Tenant.slug, Tenant.name, Tenant.created_at).order_by(
                    Tenant.created_at, Tenant.id
                )
            )
        ).all()
        for tenant_id, slug, name, created_at in rows:
            tz = await _hotel_timezone(session, tenant_id)
            hotels.append(
                OperatorHotel(
                    tenant_id=tenant_id,
                    slug=slug,
                    name=name,
                    connected_on=created_at.astimezone(tz).date() if tz is not None else None,
                )
            )
    return hotels


async def hotel_by_code(slug: str) -> OperatorHotel | None:
    """Отель по коду; нет — None. `connected_on is None` — подключение не завершено."""
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(Tenant.id, Tenant.name, Tenant.created_at).where(Tenant.slug == slug)
            )
        ).one_or_none()
        if row is None:
            return None
        tenant_id, name, created_at = row
        tz = await _hotel_timezone(session, tenant_id)
    return OperatorHotel(
        tenant_id=tenant_id,
        slug=slug,
        name=name,
        connected_on=created_at.astimezone(tz).date() if tz is not None else None,
    )


async def staff_by_service(tenant_id: uuid.UUID) -> dict[str, int]:
    """Сколько активных людей в каждой службе отеля: ключ службы → число (§6).

    Активный — членство `active` у активной учётки, как у `has_active_manager`. Служб без
    людей в ответе нет; у менеджера служб нет (spec 0045 §2). Считает Python: людей
    в отеле — десятки, а массив служб у членства — несколько ключей."""
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(TenantMembership.service_keys)
            .join(User, User.id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
        counts: dict[str, int] = {}
        for keys in rows:
            for key in set(keys):
                counts[key] = counts.get(key, 0) + 1
    return counts


async def _hotel_timezone(session: AsyncSession, tenant_id: uuid.UUID) -> tzinfo | None:
    """Пояс отеля из конфига; конфига нет — None (подключение не завершено)."""
    try:
        return (await load_tenant_config(session, tenant_id)).tzinfo
    except AppError as error:
        if error.code == TENANT_NOT_CONFIGURED_ERROR_CODE:
            return None
        if error.code != TENANT_CONFIG_INVALID_ERROR_CODE:
            raise
    # Дрейф конфига (ERR-PLATFORM-006) — беда отеля, а не списка: дата по UTC.
    logger.warning("operator.hotel_config_unreadable", tenant_id=str(tenant_id))
    return UTC
