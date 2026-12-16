"""Правка шапки запроса, менеджер и смена статуса (spec 0098 §4).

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
    invalid_transition,
    load_inquiry,
    sales_config,
    setting_missing,
)
from hospitality.modules.sales.events import SalesInquiryStatusChanged
from hospitality.modules.sales.models import (
    InquiryKind,
    InquiryStatus,
    SalesInquiry,
    SalesMilestone,
)
from hospitality.modules.sales.schemas import InquiryRead, InquiryUpdate, SalesActor, StatusChange
from hospitality.modules.sales.service import (
    build_read,
    check_client_and_contact,
    check_manager,
    derive_kind,
)
from hospitality.modules.sales.steps import can_transition, is_open
from hospitality.platform.sales_access import SalesDepartment
from hospitality.platform.sales_config import LOST_REASON_SAME_GROUP
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


def require_open(row: SalesInquiry) -> None:
    if not is_open(row.status):
        raise invalid_transition(f"Inquiry is {row.status.value}")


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
        await check_client_and_contact(session, client_id, contact_id)
        for field, value in changes.items():
            setattr(row, field, value)
        row.client_id, row.contact_id = client_id, contact_id
        if (
            row.department is SalesDepartment.ROOMS
            and row.kind is not InquiryKind.AGREEMENT
            and "rooms_count" in changes
            and not await _has_milestones(session, row.id)
        ):
            row.kind = derive_kind(row.department, row.kind, row.rooms_count, config.sales)
        await session.flush()
        read = await build_read(session, actor, row)
    logger.info(
        "sales.inquiry_updated",
        inquiry_id=str(inquiry_id),
        fields=sorted(changes),
        kind=read.kind.value,
        actor_user_id=str(actor.user_id),
    )
    return read


async def _has_milestones(session: AsyncSession, inquiry_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(SalesMilestone.id).where(SalesMilestone.inquiry_id == inquiry_id).limit(1)
    )
    return found is not None


async def assign_inquiry_manager(
    actor: SalesActor, inquiry_id: uuid.UUID, manager_user_id: uuid.UUID | None
) -> InquiryRead:
    """Назначить менеджера открытого запроса (None — снять): сотрудник того же отдела."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        department = row.department
    if manager_user_id is not None:
        await check_manager(manager_user_id, department)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        row.manager_user_id = manager_user_id
        await session.flush()
        read = await build_read(session, actor, row)
    logger.info(
        "sales.inquiry_manager_assigned",
        inquiry_id=str(inquiry_id),
        manager_user_id=str(manager_user_id) if manager_user_id else None,
        actor_user_id=str(actor.user_id),
    )
    return read


async def change_inquiry_status(
    actor: SalesActor, inquiry_id: uuid.UUID, change: StatusChange
) -> InquiryRead:
    """Сменить статус по таблице переходов; иначе 002. Причина отказа не из списка — 008."""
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
        now = utc_now()
        row.status = change.status
        row.lost_reason = change.lost_reason
        if change.status is InquiryStatus.CONFIRMED:
            row.confirmed_at = now
        if not is_open(change.status):
            row.closed_at = now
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
    logger.info(
        "sales.inquiry_status_changed",
        inquiry_id=str(inquiry_id),
        from_status=previous.value,
        to_status=change.status.value,
        lost_reason=change.lost_reason,
        actor_user_id=str(actor.user_id),
    )
    return read
