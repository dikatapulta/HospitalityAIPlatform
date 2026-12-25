"""Деньги запроса глазами человека (spec 0107 §4–§5): сколько оплачено по вехе, строка денег
запроса, вкладка «Деньги» отдела и задолженность, переплата у клиента; шаги, которые открывают
подтверждённые деньги.

Оплачено по вехе — сумма **подтверждённых** распределений, а не отметка: поступление само ничего
не оплачивает (P-9). «Получено» — входящие минус исходящие, без «не наших» и повторов; поступление
на несколько запросов считается каждому своей частью, его нераспределённый остаток — запросу,
по которому оно пришло. Переплата — сколько получено сверх вех к получению: нераспределённый
остаток и излишек над уменьшенной вехой (§3).

Деньги отдела видит тот, у кого в отделе `finance`; со `work` без `finance` — свои запросы
(spec 0108 §3: «свои»), «Без запроса» — любой, кто ведёт отдел или подтверждает оплату.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from decimal import Decimal

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    forbidden,
    hotel_today,
    load_inquiry,
    not_found,
    sales_config,
)
from hospitality.modules.sales.events import SalesMilestoneMarked
from hospitality.modules.sales.models import (
    InquiryStatus,
    PaymentKind,
    SalesInquiry,
    SalesMilestone,
    SalesPayment,
)
from hospitality.modules.sales.money_models import (
    ReceiptDirection,
    ReceiptState,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.money_schemas import (
    ClientMoney,
    DebtRead,
    InquiryMoney,
    MoneyQueue,
    PaymentRead,
    ReceiptRead,
)
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.receipt_match import build_receipt_read, returned_by_link
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import STEPS_BY_KIND, MilestoneKey, is_open
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_ZERO = Decimal(0)
_MONEY_HANDS = (SalesPermission.WORK, SalesPermission.CONFIRM_PAYMENT)


async def payment_reads(
    session: AsyncSession, inquiry_ids: Iterable[uuid.UUID]
) -> list[PaymentRead]:
    """Вехи запросов со сколько отнесено и сколько подтверждено — по сроку."""
    ids = list(inquiry_ids)
    if not ids:
        return []
    sums = (
        select(
            SalesReceiptAllocation.payment_id,
            func.sum(SalesReceiptAllocation.amount).label("allocated"),
            func.sum(
                case(
                    (
                        SalesReceiptAllocation.confirmed_at.is_not(None),
                        SalesReceiptAllocation.amount,
                    ),
                    else_=_ZERO,
                )
            ).label("confirmed"),
        )
        .group_by(SalesReceiptAllocation.payment_id)
        .subquery()
    )
    rows = await session.execute(
        select(SalesPayment, sums.c.allocated, sums.c.confirmed)
        .outerjoin(sums, sums.c.payment_id == SalesPayment.id)
        .where(SalesPayment.inquiry_id.in_(ids))
        .order_by(SalesPayment.due_date, SalesPayment.created_at)
    )
    return [
        PaymentRead.model_validate(payment).model_copy(
            update={"allocated": allocated or _ZERO, "confirmed": confirmed or _ZERO}
        )
        for payment, allocated, confirmed in rows
    ]


def prepayment_closed(payments: Sequence[PaymentRead]) -> bool:
    """Вехи предоплаты есть и все закрыты подтверждёнными деньгами или решением (§4)."""
    prepayments = [p for p in payments if p.kind is PaymentKind.PREPAYMENT]
    return bool(prepayments) and all(p.closed for p in prepayments)


def incoming_closed(payments: Sequence[PaymentRead]) -> bool:
    incoming = [p for p in payments if p.kind is not PaymentKind.REFUND]
    return bool(incoming) and all(p.closed for p in incoming)


async def sync_money_steps(session: AsyncSession, actor: SalesActor, row: SalesInquiry) -> None:
    """Поставить «Предоплата получена» и «Оплата получена», когда подтверждённые деньги (или
    «Продолжить без полной оплаты») закрыли вехи. Отметку не снимает: подтверждённое не
    снимается (043)."""
    if not is_open(row.status):
        return
    payments = await payment_reads(session, [row.id])
    wanted = {
        MilestoneKey.PREPAYMENT_RECEIVED: prepayment_closed(payments),
        MilestoneKey.PAYMENT_RECEIVED: incoming_closed(payments),
    }
    steps = STEPS_BY_KIND[row.kind]
    marked = set(
        await session.scalars(select(SalesMilestone.key).where(SalesMilestone.inquiry_id == row.id))
    )
    for key, closed in wanted.items():
        if closed and key in steps and key.value not in marked:
            session.add(
                SalesMilestone(inquiry_id=row.id, key=key.value, marked_by_user_id=actor.user_id)
            )
            await session.flush()
            await publish(session, SalesMilestoneMarked(inquiry_id=row.id, key=key.value))
            logger.info(
                "sales.milestone_marked",
                inquiry_id=str(row.id),
                key=key.value,
                actor_user_id=str(actor.user_id),
                by_money=True,
            )


def can_see_money(actor: SalesActor, department: SalesDepartment) -> bool:
    return actor.can(SalesPermission.FINANCE, department) or actor.can(
        SalesPermission.WORK, department
    )


def _own_ids(actor: SalesActor, department: SalesDepartment) -> set[uuid.UUID] | None:
    """Чьи запросы видит в деньгах отдела: None — все (`finance`), иначе свои и замещаемых."""
    if actor.can(SalesPermission.FINANCE, department):
        return None
    absent = {g.absent_user_id for g in actor.deputy_for if g.department is department}
    return {actor.user_id, *absent}


async def _related_receipts(session: AsyncSession, inquiry_id: uuid.UUID) -> list[SalesReceipt]:
    allocated_here = (
        select(SalesReceiptAllocation.receipt_id)
        .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
        .where(SalesPayment.inquiry_id == inquiry_id)
    )
    return list(
        await session.scalars(
            select(SalesReceipt)
            .where(or_(SalesReceipt.inquiry_id == inquiry_id, SalesReceipt.id.in_(allocated_here)))
            .order_by(SalesReceipt.received_on, SalesReceipt.created_at)
        )
    )


async def _received_part(
    session: AsyncSession, inquiry_id: uuid.UUID, receipts: Sequence[SalesReceipt]
) -> Decimal:
    """«Получено» запросом: части распределений к его вехам и нераспределённый остаток
    поступлений, пришедших по нему; исходящие — с минусом."""
    counted = [r for r in receipts if r.state is ReceiptState.RECEIVED]
    if not counted:
        return _ZERO
    parts: dict[uuid.UUID, Decimal] = {
        key: value
        for key, value in await session.execute(
            select(SalesReceiptAllocation.receipt_id, func.sum(SalesReceiptAllocation.amount))
            .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
            .where(
                SalesPayment.inquiry_id == inquiry_id,
                SalesReceiptAllocation.receipt_id.in_([r.id for r in counted]),
            )
            .group_by(SalesReceiptAllocation.receipt_id)
        )
    }
    total = _ZERO
    for receipt in counted:
        part = parts.get(receipt.id, _ZERO)
        if receipt.inquiry_id == inquiry_id:
            part += receipt.amount - receipt.allocated_amount
        total += part if receipt.direction is ReceiptDirection.IN else -part
    return total


async def money_of(session: AsyncSession, actor: SalesActor, row: SalesInquiry) -> InquiryMoney:
    config = await sales_config(actor)
    payments = await payment_reads(session, [row.id])
    incoming = [p for p in payments if p.kind is not PaymentKind.REFUND]
    refunds = [p for p in payments if p.kind is PaymentKind.REFUND]
    receipts = await _related_receipts(session, row.id)
    received = await _received_part(session, row.id, receipts)
    due = sum((p.amount for p in incoming), _ZERO)
    accepted_total = await session.scalar(
        select(SalesQuote.total).where(
            SalesQuote.inquiry_id == row.id, SalesQuote.status == QuoteStatus.ACCEPTED
        )
    )
    return InquiryMoney(
        inquiry_id=row.id,
        due=due,
        received=received,
        allocated=sum((p.allocated for p in incoming), _ZERO),
        confirmed=sum((p.confirmed for p in incoming), _ZERO),
        debt=sum((p.outstanding for p in incoming), _ZERO),
        overpayment=max(received - due, _ZERO),
        refund_due=sum((p.amount for p in refunds), _ZERO),
        refunded=sum((p.confirmed for p in refunds), _ZERO),
        accepted_total=accepted_total,
        plan_difference=accepted_total - due if accepted_total is not None else None,
        payments=payments,
        receipts=[await build_receipt_read(session, actor, r, config) for r in receipts],
    )


async def inquiry_money(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryMoney:
    """Строка денег запроса: вехи, поступления и итоги (§5); без `work` и `finance` — 006."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        if not can_see_money(actor, row.department):
            raise forbidden("Sales access does not allow finance")
        return await money_of(session, actor, row)


async def list_receipts(
    actor: SalesActor, department: SalesDepartment, queue: MoneyQueue
) -> list[ReceiptRead]:
    """Вкладка «Деньги» отдела: «Новые поступления» · «Без запроса» · «Ждут подтверждения»."""
    config = await sales_config(actor)
    if not actor.can_view(department):
        raise not_found("Sales department")
    if not (
        can_see_money(actor, department) or actor.can(SalesPermission.CONFIRM_PAYMENT, department)
    ):
        raise forbidden("Sales access does not allow finance")
    own = _own_ids(actor, department)
    inquiries = select(SalesInquiry.id).where(SalesInquiry.department == department)
    if own is not None:
        inquiries = inquiries.where(SalesInquiry.manager_user_id.in_(own))
    query = select(SalesReceipt).where(SalesReceipt.state == ReceiptState.RECEIVED)
    if queue is MoneyQueue.NEW:
        query = query.where(
            SalesReceipt.allocated_amount == 0, SalesReceipt.inquiry_id.in_(inquiries)
        )
    elif queue is MoneyQueue.NO_INQUIRY:
        query = query.where(SalesReceipt.allocated_amount == 0, SalesReceipt.inquiry_id.is_(None))
    else:
        waiting = (
            select(SalesReceiptAllocation.receipt_id)
            .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
            .where(
                SalesReceiptAllocation.confirmed_at.is_(None),
                SalesPayment.inquiry_id.in_(inquiries),
            )
        )
        query = query.where(SalesReceipt.id.in_(waiting))
    async with session_scope() as session:
        rows = await session.scalars(
            query.order_by(SalesReceipt.received_on.desc(), SalesReceipt.created_at.desc())
        )
        return [
            await build_receipt_read(session, actor, r, config)
            for r in rows
            if queue is not MoneyQueue.NEW or not await returned_by_link(r)
        ]


async def list_debts(actor: SalesActor, department: SalesDepartment) -> list[DebtRead]:
    """«Задолженность»: вехи к получению с прошедшим сроком и неполной подтверждённой оплатой,
    по плательщикам, старший долг первым. Отказ и передача в бронирование долгом не считаются."""
    config = await sales_config(actor)
    if not actor.can_view(department):
        raise not_found("Sales department")
    if not can_see_money(actor, department):
        raise forbidden("Sales access does not allow finance")
    today = hotel_today(config)
    query = select(SalesInquiry).where(
        SalesInquiry.department == department,
        SalesInquiry.status.not_in((InquiryStatus.LOST, InquiryStatus.TRANSFERRED)),
        SalesInquiry.id.in_(
            select(SalesPayment.inquiry_id).where(
                SalesPayment.kind != PaymentKind.REFUND, SalesPayment.due_date < today
            )
        ),
    )
    own = _own_ids(actor, department)
    if own is not None:
        query = query.where(SalesInquiry.manager_user_id.in_(own))
    async with session_scope() as session:
        inquiries = {row.id: row for row in await session.scalars(query)}
        payments = await payment_reads(session, inquiries)
    debts = [
        DebtRead(
            payment_id=p.id,
            inquiry_id=p.inquiry_id,
            inquiry_number=inquiries[p.inquiry_id].number,
            department=department,
            payer_client_id=_payer(inquiries[p.inquiry_id]),
            kind=p.kind,
            amount=p.amount,
            confirmed=p.confirmed,
            outstanding=p.outstanding,
            due_date=p.due_date,
            days_overdue=(today - p.due_date).days,
        )
        for p in payments
        if p.kind is not PaymentKind.REFUND and p.due_date < today and p.outstanding > 0
    ]
    return sorted(debts, key=lambda d: (str(d.payer_client_id or ""), -d.days_overdue))


async def client_money(actor: SalesActor, client_id: uuid.UUID) -> ClientMoney:
    """Деньги клиента-плательщика по запросам, деньги которых сотрудник видит: долг и
    «Переплата {сумма}» — её «Отнести к другой вехе» · «Оформить возврат» · оставить авансом."""
    await sales_config(actor)
    departments = [d for d in SalesDepartment if can_see_money(actor, d)]
    if not departments:
        raise forbidden("Sales access does not allow finance")
    debt = overpayment = _ZERO
    async with session_scope() as session:
        rows = await session.scalars(
            select(SalesInquiry).where(
                func.coalesce(SalesInquiry.payer_client_id, SalesInquiry.client_id) == client_id,
                SalesInquiry.department.in_(departments),
            )
        )
        for row in rows:
            own = _own_ids(actor, row.department)
            if own is not None and row.manager_user_id not in own:
                continue
            money = await money_of(session, actor, row)
            debt += money.debt
            overpayment += money.overpayment
    return ClientMoney(client_id=client_id, debt=debt, overpayment=overpayment)


def _payer(row: SalesInquiry) -> uuid.UUID | None:
    return row.payer_client_id or row.client_id


def money_hands(actor: SalesActor, departments: Iterable[SalesDepartment]) -> bool:
    """Записать поступление, отметить «не наша» или «то же» — ведёт отдел или подтверждает
    оплату хоть в одном из отделов (без отдела — в любом)."""
    wanted = list(departments) or list(SalesDepartment)
    return any(actor.can(p, d) for p in _MONEY_HANDS for d in wanted)
