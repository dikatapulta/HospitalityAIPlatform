"""Пуши участникам записки (spec 0077 §3, §9; #936, PR 4б-2) — канон `staff_push.deliver`,
как уведомление о привязке (`platform/staff_passkey_notice.py`).

Текст — без заголовка записки и без решения: пуш видно на заблокированном экране
(§9). Решение называет только пуш подписавшим о возврате и отказе (#1871). Нажатие
ведёт на карточку записи. Шаг записи уже записан, когда идёт пуш: сбой
службы пуша его не отменяет — запись видна во вкладке «Ждут меня» и числом в меню.
Поэтому сбой не поднимается выше, а пишется WARNING (ERROR унёс бы в Sentry тело
запроса, #433). Пуша на контуре нет — молча ничего. В логах — id записи и числа.
Требование объяснения (PR 5б) шлётся тем же путём: вместо id записи — id требования;
смена хранителя архива и скачивание архива суперадмином — менеджерам отеля (spec 0088 §3).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Final

from sqlalchemy import select

from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_push import PushMessage, StaffPushSubscription, deliver
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.web_push import PushOutcome, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_texts as texts

logger = get_logger(module=__name__)

# Сутки: телефон, выключенный на ночь, получит уведомление утром.
MEMO_PUSH_TTL_SECONDS: Final = 86_400


async def notify(
    tenant_id: uuid.UUID,
    memo_id: uuid.UUID,
    user_ids: Collection[uuid.UUID],
    body: str,
    *,
    url: str,
) -> int:
    """Пуш на все телефоны этих сотрудников в этом отеле; число доставленных."""
    if web_push_or_none() is None or not user_ids:
        return 0
    try:
        return await _send(tenant_id, memo_id, user_ids, body, url=url)
    except Exception:
        logger.warning("memo_push_failed", memo_id=str(memo_id), exc_info=True)
        return 0


async def _hotel_managers(tenant_id: uuid.UUID) -> list[uuid.UUID]:
    """Действующие менеджеры отеля, без суперадмина."""
    return [
        member.user_id
        for member in await list_tenant_members(tenant_id)
        if member.role_key is StaffRole.MANAGER
        and member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
        and not member.is_platform_admin
    ]


async def notify_keeper_change(staff: StaffContext, keeper_id: uuid.UUID) -> int:
    """Сменился хранитель архива (spec 0088 §3) — всем действующим менеджерам отеля, без
    имени; метка — id сотрудника. Пуша на контуре нет — строку хранителя показывают
    «Сотрудники», а смену — «Журнал изменений»."""
    return await notify(
        staff.tenant_id,
        keeper_id,
        await _hotel_managers(staff.tenant_id),
        texts.PUSH_KEEPER,
        url=f"/staff/{staff.tenant_slug}/team",
    )


async def notify_superadmin_export(staff: StaffContext, body: str, export_id: uuid.UUID) -> int:
    """Суперадмин скачал архив месяца (#1358) или выгрузку за период (#1396) — всем
    действующим менеджерам отеля; текст — какой файл, метка — id выгрузки. Пуша на контуре
    нет — менеджеры видят выгрузку в «Журнале изменений» (её пишет модуль, sec#47), участники
    вошедших записок — на карточке."""
    return await notify(
        staff.tenant_id,
        export_id,
        await _hotel_managers(staff.tenant_id),
        body,
        url=f"/staff/{staff.tenant_slug}/memos",
    )


async def _send(
    tenant_id: uuid.UUID,
    memo_id: uuid.UUID,
    user_ids: Collection[uuid.UUID],
    body: str,
    *,
    url: str,
) -> int:
    # Одна метка на запись: следующий шаг заменяет прежнее уведомление, а не копит их.
    message = PushMessage(title=texts.PUSH_TITLE, body=body, url=url, tag=f"memo-{memo_id}")
    with tenant_context(tenant_id):
        async with session_scope() as session:
            subscriptions = list(
                await session.scalars(
                    select(StaffPushSubscription).where(
                        StaffPushSubscription.user_id.in_(set(user_ids))
                    )
                )
            )
        delivered = 0
        for subscription in subscriptions:
            delivery = await deliver(subscription, message, ttl_seconds=MEMO_PUSH_TTL_SECONDS)
            delivered += delivery.outcome is PushOutcome.DELIVERED
    logger.info(
        "memo_push_sent",
        memo_id=str(memo_id),
        recipients=len(set(user_ids)),
        subscriptions=len(subscriptions),
        delivered=delivered,
    )
    return delivered
