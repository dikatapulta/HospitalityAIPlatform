"""Пуш владельцу учётки о ней самой — на все его телефоны во всех отелях его членств.

Учётка одна на человека, а подписки телефонов — у каждого отеля свои: сотрудник двух отелей
мог включить уведомления только в другом. Потребители — уведомление о привязке устройства
(`staff_passkey_notice.py`) и о подтверждении паролем на общем экране
(`staff_confirm_colleague.py`). Отправка и её последствия — канон `staff_push.deliver`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import select

from hospitality.platform.config import load_tenant_config
from hospitality.platform.models import MembershipStatus, TenantMembership
from hospitality.platform.staff_push import PushMessage, StaffPushSubscription, deliver
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.web_push import PushOutcome
from hospitality.shared.tenancy import tenant_context

# Сутки: телефон, выключенный на ночь, получит уведомление утром.
ACCOUNT_PUSH_TTL_SECONDS: Final = 86_400
_UTC: Final = ZoneInfo("UTC")


@dataclass(frozen=True)
class AccountPushResult:
    subscriptions: int
    delivered: int


def format_moment(moment: datetime, tz: ZoneInfo) -> str:
    return moment.astimezone(tz).strftime("%d.%m.%Y %H:%M")


async def hotel_timezone(tenant_id: uuid.UUID) -> ZoneInfo:
    """Пояс отеля, где это случилось; конфига нет — UTC."""
    async with platform_session_scope() as session:
        try:
            return (await load_tenant_config(session, tenant_id)).tzinfo
        except AppError:
            return _UTC


async def push_to_account(user_id: uuid.UUID, message: PushMessage) -> AccountPushResult:
    """Одно сообщение на все подписки учётки во всех отелях её действующих членств."""
    async with platform_session_scope() as session:
        member_tenants = list(
            await session.scalars(
                select(TenantMembership.tenant_id).where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
        )
    sent = delivered = 0
    for member_tenant in member_tenants:
        with tenant_context(member_tenant):
            async with session_scope() as session:
                subscriptions = list(
                    await session.scalars(
                        select(StaffPushSubscription).where(
                            StaffPushSubscription.user_id == user_id
                        )
                    )
                )
            for subscription in subscriptions:
                delivery = await deliver(
                    subscription, message, ttl_seconds=ACCOUNT_PUSH_TTL_SECONDS
                )
                sent += 1
                delivered += delivery.outcome is PushOutcome.DELIVERED
    return AccountPushResult(subscriptions=sent, delivered=delivered)
