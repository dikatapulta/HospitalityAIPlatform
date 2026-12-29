"""Правка шапки запроса и смена статуса (spec 0098 §3, §4); ответственный — `assignment.py`.

Правка дат или числа номеров снимает «Проверено в PMS», если расчёт от неё изменился (§5).
Переходы — таблица `steps.STATUS_TRANSITIONS`; повтор того же статуса — без изменений (P-8).
Отказ — с причиной из списка отеля; причину «Группа пришла через другого заказчика» получает
только запрос, признанный одной группой с другим: она не идёт в долю отказов (`grouping.py`).
`transferred` ставит только «Передать в отдел бронирования».
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    load_inquiry,
    require_open,
    sales_config,
    setting_missing,
)
from hospitality.modules.sales.availability import refresh_availability
from hospitality.modules.sales.events import SalesInquiryStatusChanged
from hospitality.modules.sales.models import (
    InquiryKind,
    SalesMilestone,
)
from hospitality.modules.sales.payment_links import revoke_inquiry_links
from hospitality.modules.sales.schemas import InquiryRead, InquiryUpdate, SalesActor, StatusChange
from hospitality.modules.sales.service import build_read, check_roles, derive_kind, own_role
from hospitality.modules.sales.status_journal import apply_status
from hospitality.modules.sales.steps import can_transition, is_open
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.sales_config import LOST_REASON_SAME_GROUP
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_AVAILABILITY_FIELDS = frozenset({"check_in", "check_out", "rooms_count"})


async def update_inquiry(
    actor: SalesActor, inquiry_id: uuid.UUID, data: InquiryUpdate
) -> InquiryRead:
    """Поправить шапку открытого запроса. Пока отметок нет, вид отдела номеров следует за
    числом номеров по порогу; после первой отметки вид не меняется — отметки принадлежат ему."""
    config = await sales_config(actor)
    changes = data.model_dump(include=data.model_fields_set)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        client_id = changes.get("client_id", row.client_id)
        contact_id = changes.get("contact_id", row.contact_id)
        if "client_id" in changes and "contact_id" not in changes and client_id != row.client_id:
            contact_id = None  # контакт прежнего клиента новому не принадлежит
        payer_id = changes.get("payer_client_id", row.payer_client_id)
        recipient_id = changes.get("recipient_client_id", row.recipient_client_id)
        await check_roles(
            session,
            client_id=client_id,
            contact_id=contact_id,
            payer_client_id=payer_id,
            recipient_client_id=recipient_id,
        )
        for field, value in changes.items():
            setattr(row, field, value)
        row.client_id, row.contact_id = client_id, contact_id
        row.payer_client_id = own_role(payer_id, client_id)
        row.recipient_client_id = own_role(recipient_id, client_id)
        if (
            row.department is SalesDepartment.ROOMS
            and row.kind is not InquiryKind.AGREEMENT
            and "rooms_count" in changes
            and not await _has_milestones(session, row.id)
        ):
            row.kind = derive_kind(row.department, row.kind, row.rooms_count, config.sales)
        await session.flush()
        if _AVAILABILITY_FIELDS & changes.keys():
            await refresh_availability(session, row)
        read = await build_read(session, actor, row)
    logger.info(
        "sales.inquiry_updated",
        inquiry_id=str(inquiry_id),
        fields=sorted(changes),
        kind=read.kind.value,
        **acting(actor, read.department),
    )
    return read


async def _has_milestones(session: AsyncSession, inquiry_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(SalesMilestone.id).where(SalesMilestone.inquiry_id == inquiry_id).limit(1)
    )
    return found is not None


async def change_inquiry_status(
    actor: SalesActor, inquiry_id: uuid.UUID, change: StatusChange
) -> InquiryRead:
    """Сменить статус по таблице переходов; иначе 002. Причина отказа не из списка — 008.
    Запрос закрыт — ссылки на оплату его вех отзываются."""
    config = await sales_config(actor)
    if (
        change.lost_reason is not None
        and config.sales.lost_reason_label(change.lost_reason) is None
    ):
        raise setting_missing(f"Lost reason {change.lost_reason!r} is not in the hotel list")
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        previous = row.status
        if previous is change.status and row.lost_reason == change.lost_reason:
            return await build_read(session, actor, row)
        if not can_transition(previous, change.status):
            raise invalid_transition(f"{previous.value} → {change.status.value} is not allowed")
        if change.lost_reason == LOST_REASON_SAME_GROUP and row.same_group_id is None:
            raise invalid_transition("Same-group loss needs inquiries linked as one group")
        apply_status(
            session,
            row,
            change.status,
            lost_reason=change.lost_reason,
            by_user_id=actor.user_id,
            on_behalf_of_user_id=actor.on_behalf_of(SalesPermission.WORK, row.department),
            now=utc_now(),
        )
        await session.flush()
        await publish(
            session,
            SalesInquiryStatusChanged(
                inquiry_id=row.id,
                from_status=previous,
                to_status=change.status,
                lost_reason=change.lost_reason,
            ),
        )
        read = await build_read(session, actor, row)
    if not is_open(change.status):
        await revoke_inquiry_links(actor, inquiry_id, reason="inquiry_closed")
    logger.info(
        "sales.inquiry_status_changed",
        inquiry_id=str(inquiry_id),
        from_status=previous.value,
        to_status=change.status.value,
        lost_reason=change.lost_reason,
        **acting(actor, read.department),
    )
    return read
