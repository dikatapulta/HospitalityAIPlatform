"""Порог группы, передача в отдел бронирования и «одна группа — несколько заказчиков»
(spec 0098 §4).

**Передача.** Бронь ниже порога ведёт отдел бронирования: «Передать» заводит заявку в службе
`booking_category_key` (как витрина, spec 0069) и ставит запросу `transferred`. Id заявки
выводится из id запроса (`uuid5`): повтор после сбоя находит ту же заявку, а не вторую (P-8).
В тексте заявки — номер запроса, номера и даты, без имён и контактов: заявку видит вся служба,
контакты живут в карточке запроса (довод витрины, spec 0069 §3).

**Одна группа.** Один турист-организатор часто пишет в отель через двух-трёх агентов.
Похожие — открытые запросы отдела номеров других клиентов с заездом ±1 день и числом номеров
±20 %. «Это одна группа» даёт им общий `same_group_id`, «Разные группы» убирает пару из
подсказки. Отказ «Группа пришла через другого заказчика» в долю отказов не идёт.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Final

from sqlalchemy import select

from hospitality.modules.requests import api as requests_api
from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    load_inquiry,
    require_open,
    sales_config,
    setting_missing,
)
from hospitality.modules.sales.events import SalesInquiryStatusChanged
from hospitality.modules.sales.models import InquiryKind, InquiryStatus, SalesInquiry
from hospitality.modules.sales.payment_links import revoke_inquiry_links
from hospitality.modules.sales.schemas import InquiryRead, SalesActor
from hospitality.modules.sales.service import build_read, list_reads
from hospitality.modules.sales.status_journal import apply_status
from hospitality.modules.sales.steps import TRANSFERABLE_STATUSES, is_open
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.sales_config import LOST_REASON_DUPLICATE, LOST_REASON_SAME_GROUP
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import publish
from hospitality.shared.humanize import month_day_ru
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Пространство id заявок передачи: id заявки = uuid5(это, id запроса) — постоянно навсегда.
_TRANSFER_NAMESPACE: Final = uuid.UUID("5b0e6f6c-2f61-4d0c-9a51-0c1b8a0a1512")
_SIMILAR_DAYS: Final = 1
_SIMILAR_SHARE: Final = 0.2


def counts_as_loss(status: InquiryStatus, lost_reason: str | None) -> bool:
    """Идёт ли запрос в долю отказов: отказ, кроме «группа пришла через другого заказчика»
    и «Дубль» (§7) — клиент в них не отказывался."""
    return status is InquiryStatus.LOST and lost_reason not in (
        LOST_REASON_SAME_GROUP,
        LOST_REASON_DUPLICATE,
    )


def transfer_summary(row: SalesInquiry) -> str:
    """Суть заявки службе бронирования — без имён и контактов клиента."""
    parts = [f"Запрос П-{row.number} из отдела продаж"]
    if row.rooms_count is not None:
        parts.append(f"номеров: {row.rooms_count}")
    if row.check_in is not None and row.check_out is not None:
        parts.append(f"{month_day_ru(row.check_in)} – {month_day_ru(row.check_out)}")
    return ", ".join(parts)


async def keep_in_sales(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryRead:
    """«Оставить в отделе продаж»: подсказка передачи больше не показывается."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        if not row.kept_in_sales:
            row.kept_in_sales = True
            await session.flush()
            logger.info(
                "sales.inquiry_kept_in_sales",
                inquiry_id=str(inquiry_id),
                **acting(actor, row.department),
            )
        return await build_read(session, actor, row)


async def transfer_to_booking(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryRead:
    """«Передать в отдел бронирования»: заявка в службе и статус `transferred`. Только бронь
    отдела номеров, о которой ещё не договорились (002); службы нет в настройках — 008."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        if row.status is InquiryStatus.TRANSFERRED:
            return await build_read(session, actor, row)
        _check_transferable(row)
        summary = transfer_summary(row)
    category_key = config.sales.booking_category_key
    if category_key is None:
        raise setting_missing("Booking service is not set in the sales settings")
    category_id = next(
        (c.id for c in await requests_api.list_categories() if c.key == category_key), None
    )
    if category_id is None:
        logger.error("sales.booking_category_missing", category_key=category_key)
        raise setting_missing(f"Service {category_key!r} does not exist")
    request_id = uuid.uuid5(_TRANSFER_NAMESPACE, str(inquiry_id))
    await requests_api.create_request(
        requests_api.ServiceRequestCreate(
            category_id=category_id,
            origin=requests_api.ServiceRequestOrigin.STAFF_MANUAL,
            summary=summary,
        ),
        request_id=request_id,
        acting_user=actor.staff,
    )
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        if row.status is not InquiryStatus.TRANSFERRED:
            _check_transferable(row)
            previous = apply_status(
                session,
                row,
                InquiryStatus.TRANSFERRED,
                lost_reason=None,
                by_user_id=actor.user_id,
                on_behalf_of_user_id=actor.on_behalf_of(SalesPermission.WORK, row.department),
                now=utc_now(),
            )
            row.booking_request_id = request_id
            await session.flush()
            await publish(
                session,
                SalesInquiryStatusChanged(
                    inquiry_id=row.id,
                    from_status=previous,
                    to_status=InquiryStatus.TRANSFERRED,
                    booking_request_id=request_id,
                ),
            )
            logger.info(
                "sales.inquiry_transferred",
                inquiry_id=str(inquiry_id),
                request_id=str(request_id),
                **acting(actor, row.department),
            )
        read = await build_read(session, actor, row)
    await revoke_inquiry_links(actor, inquiry_id, reason="inquiry_closed")
    return read


def _check_transferable(row: SalesInquiry) -> None:
    if (
        row.department is not SalesDepartment.ROOMS
        or row.kind is not InquiryKind.BOOKING
        or row.status not in TRANSFERABLE_STATUSES
    ):
        raise invalid_transition("Only an open booking below the group threshold is transferred")


def _is_similar(row: SalesInquiry, other: SalesInquiry) -> bool:
    if row.check_in is None or other.check_in is None or row.rooms_count is None:
        return False
    if other.rooms_count is None:
        return False
    if abs((other.check_in - row.check_in).days) > _SIMILAR_DAYS:
        return False
    return abs(other.rooms_count - row.rooms_count) <= _SIMILAR_SHARE * row.rooms_count


async def find_similar_inquiries(actor: SalesActor, inquiry_id: uuid.UUID) -> list[InquiryRead]:
    """Похожие открытые запросы других клиентов (±1 день заезда, ±20 % номеров), ещё не
    связанные с этим и не отмеченные «Разные группы»."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        # Связанный запрос номеров видит и отдел залов — но не соседние запросы номеров.
        if (
            row.department is not SalesDepartment.ROOMS
            or row.check_in is None
            or not actor.can_view(SalesDepartment.ROOMS)
        ):
            return []
        window = timedelta(days=_SIMILAR_DAYS)
        candidates = await session.scalars(
            select(SalesInquiry).where(
                SalesInquiry.id != row.id,
                SalesInquiry.department == SalesDepartment.ROOMS,
                SalesInquiry.status.not_in(
                    [InquiryStatus.CLOSED, InquiryStatus.LOST, InquiryStatus.TRANSFERRED]
                ),
                SalesInquiry.check_in.between(row.check_in - window, row.check_in + window),
            )
        )
        similar = [
            other
            for other in candidates
            if _is_similar(row, other)
            and (row.client_id is None or other.client_id != row.client_id)
            and (row.same_group_id is None or other.same_group_id != row.same_group_id)
            and other.id not in row.not_same_group_ids
            and row.id not in other.not_same_group_ids
        ]
        return await list_reads(session, actor, similar)


async def link_same_group(
    actor: SalesActor, inquiry_id: uuid.UUID, other_id: uuid.UUID
) -> list[InquiryRead]:
    """«Это одна группа»: оба запроса (и уже связанные с ними) получают общий `same_group_id`."""
    await sales_config(actor)
    if inquiry_id == other_id:
        raise invalid_transition("An inquiry is one group with itself already")
    async with session_scope() as session:
        rows = [
            await load_inquiry(session, actor, key, edit=True) for key in (inquiry_id, other_id)
        ]
        for row in rows:
            require_open(row)
            if row.department is not SalesDepartment.ROOMS:
                raise invalid_transition("Only room inquiries form one group")
        group_ids = {row.same_group_id for row in rows if row.same_group_id is not None}
        target = rows[0].same_group_id or rows[1].same_group_id or uuid.uuid4()
        members = list(rows)
        if group_ids:
            members += list(
                await session.scalars(
                    select(SalesInquiry).where(SalesInquiry.same_group_id.in_(group_ids))
                )
            )
        for member in members:
            member.same_group_id = target
            member.not_same_group_ids = [
                other for other in member.not_same_group_ids if other not in (inquiry_id, other_id)
            ]
        await session.flush()
        group = await session.scalars(
            select(SalesInquiry)
            .where(SalesInquiry.same_group_id == target)
            .order_by(SalesInquiry.number)
        )
        reads = await list_reads(session, actor, list(group))
    logger.info(
        "sales.inquiries_linked_same_group",
        inquiry_id=str(inquiry_id),
        other_id=str(other_id),
        group_size=len(reads),
        **acting(actor, reads[0].department),
    )
    return reads


async def mark_different_groups(
    actor: SalesActor, inquiry_id: uuid.UUID, other_id: uuid.UUID
) -> None:
    """«Разные группы»: пара больше не предлагается как похожая."""
    await sales_config(actor)
    async with session_scope() as session:
        rows = [
            await load_inquiry(session, actor, key, edit=True) for key in (inquiry_id, other_id)
        ]
        for row, other in ((rows[0], rows[1]), (rows[1], rows[0])):
            if other.id not in row.not_same_group_ids:
                row.not_same_group_ids = [*row.not_same_group_ids, other.id]
    logger.info(
        "sales.inquiries_marked_different_groups",
        inquiry_id=str(inquiry_id),
        other_id=str(other_id),
        **acting(actor, rows[0].department),
    )


async def list_same_group(actor: SalesActor, inquiry_id: uuid.UUID) -> list[InquiryRead]:
    """Запросы, признанные одной группой с этим (вместе с ним), — цены видны рядом (§4)."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        if row.same_group_id is None or not actor.can_view(SalesDepartment.ROOMS):
            return await list_reads(session, actor, [row])
        group = await session.scalars(
            select(SalesInquiry)
            .where(SalesInquiry.same_group_id == row.same_group_id)
            .order_by(SalesInquiry.number)
        )
        return await list_reads(session, actor, list(group))


def same_group_losses(group: list[InquiryRead]) -> list[InquiryRead]:
    """Кому после подтверждения одного запроса группы предлагается отказ «Группа пришла через
    другого заказчика» (§4): открытым и не подтверждённым. Никто не подтверждён — никому."""
    if not any(row.status is InquiryStatus.CONFIRMED for row in group):
        return []
    return [
        row for row in group if is_open(row.status) and row.status is not InquiryStatus.CONFIRMED
    ]
