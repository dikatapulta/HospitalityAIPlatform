"""Панель оператора: список отелей платформы (spec 0097 §3).

Только платформенная таблица `tenants`: название, код, дата подключения и завершён ли
онбординг (`tenants.config IS NULL` — «Подключение не завершено», §6 FOUNDATION).
Запросов к тенантным таблицам здесь нет — подсчёты чек-листа «До первого гостя» (§6)
добавит PR 6 плана. Дата — по поясу отеля из его конфига (FOUNDATION §9); у отеля без
конфига пояса нет, и дату он не показывает.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, tzinfo

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.config import (
    TENANT_CONFIG_INVALID_ERROR_CODE,
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    load_tenant_config,
)
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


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
