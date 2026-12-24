"""Вебхук платёжного провайдера (spec 0112 §4, FOUNDATION §8 правило 4).

`POST /payments/notifications/{tenant_slug}` — тело как есть: подпись проверяет адаптер,
до разбора. Slug выбирает тенанта (как у комнатного QR, ADR-008 §6) и секретом не является:
подлинность даёт только подпись. Онлайн-оплаты на контуре нет — 404 ERR-PAYMENTS-001 раньше
поиска отеля. Повтор уведомления — 200 с `recorded: false`: провайдеру повторять незачем.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import select

from hospitality.modules.payments.notifications import accept_notification
from hospitality.modules.payments.service import (
    ERR_PAYMENTS_NOT_FOUND,
    NOTIFICATION_PATH,
    payment_port,
)
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError, ErrorResponse
from hospitality.shared.tenancy import tenant_context

router = APIRouter(prefix=NOTIFICATION_PATH, tags=["payments"])


class NotificationAccepted(BaseModel):
    recorded: bool


@router.post(
    "/{tenant_slug}",
    summary="Уведомление провайдера об итоге платежа (подпись — у адаптера)",
    responses={
        403: {"model": ErrorResponse, "description": "Подпись не сошлась (004)"},
        404: {"model": ErrorResponse, "description": "Выключено (001), отель или платёж (005)"},
    },
)
async def payment_notification(tenant_slug: str, request: Request) -> NotificationAccepted:
    payment_port()
    tenant_id = await _tenant_id(tenant_slug)
    body = await request.body()
    with tenant_context(tenant_id):
        recorded = await accept_notification(body, request.headers)
    return NotificationAccepted(recorded=recorded)


async def deliver_to_notification_url(
    notification_url: str, body: bytes, headers: Mapping[str, str]
) -> None:
    """Доставить уведомление по адресу вебхука без HTTP — страница Fake на staging.

    Тот же путь, что `payment_notification`: slug из адреса, подпись проверяет адаптер.
    """
    payment_port()
    path = urlsplit(notification_url).path
    slug = path.removeprefix(f"{NOTIFICATION_PATH}/")
    tenant_id = await _tenant_id(slug)
    with tenant_context(tenant_id):
        await accept_notification(body, headers)


async def _tenant_id(tenant_slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == tenant_slug))
    if tenant_id is None:
        raise AppError(code=ERR_PAYMENTS_NOT_FOUND, message="Unknown hotel", status_code=404)
    return tenant_id
