"""Деньги обзора отдела (spec 0098 §8, #1514): «В работе», «Подтверждено», «Получено» и вехи
месяца — каждый показатель из своего источника, ни один не выдаётся за другой.

- «В работе» — итог последней версии предложения открытых запросов, ещё не принятых клиентом.
- «Подтверждено» — итог принятой версии. `plan_basis = stay`: номера — по ночам месяца
  (`room_months`), остальные строки — по дню заезда или мероприятия; `accepted` — весь итог в
  месяц, когда клиент принял версию. Отказ и передача в бронирование не считаются.
- «Получено» — подтверждённые распределения месяца к вехам отдела минус подтверждённые
  возвраты (spec 0107 §5): одно подтверждённое, без «информации об оплате» (P-9).
- Вехи месяца к получению и задолженность — как вкладка «Деньги» (`list_debts`).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, tzinfo
from decimal import Decimal
from typing import Final, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.models import (
    InquiryStatus,
    PaymentKind,
    SalesInquiry,
    SalesPayment,
)
from hospitality.modules.sales.money import payment_reads
from hospitality.modules.sales.money_models import SalesReceiptAllocation
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote, SalesQuoteLine
from hospitality.modules.sales.quote_rules import room_months
from hospitality.platform.sales_access import SalesDepartment

_ZERO: Final = Decimal(0)
# Отказ и передача в бронирование деньгами отдела не считаются (как задолженность).
NOT_COUNTED: Final = (InquiryStatus.LOST, InquiryStatus.TRANSFERRED)


async def latest_totals(
    session: AsyncSession, inquiry_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, tuple[Decimal, QuoteStatus]]:
    """Итог и статус последней версии предложения каждого запроса."""
    ids = list(set(inquiry_ids))
    if not ids:
        return {}
    newest = (
        select(SalesQuote.inquiry_id, func.max(SalesQuote.version).label("version"))
        .where(SalesQuote.inquiry_id.in_(ids))
        .group_by(SalesQuote.inquiry_id)
        .subquery()
    )
    rows = await session.execute(
        select(SalesQuote.inquiry_id, SalesQuote.total, SalesQuote.status).join(
            newest,
            (newest.c.inquiry_id == SalesQuote.inquiry_id)
            & (newest.c.version == SalesQuote.version),
        )
    )
    return {inquiry_id: (total, status) for inquiry_id, total, status in rows}


def in_work_amount(
    open_ids: Iterable[uuid.UUID], latest: dict[uuid.UUID, tuple[Decimal, QuoteStatus]]
) -> Decimal:
    """«В работе»: последняя версия открытого запроса, пока клиент её не принял."""
    return sum(
        (
            latest[i][0]
            for i in open_ids
            if i in latest and latest[i][1] is not QuoteStatus.ACCEPTED
        ),
        _ZERO,
    )


async def confirmed_by_inquiry(
    session: AsyncSession,
    department: SalesDepartment,
    month: date,
    basis: Literal["stay", "accepted"],
    zone: tzinfo,
) -> dict[uuid.UUID, tuple[uuid.UUID | None, Decimal]]:
    """«Подтверждено» месяца по запросам: запрос → (менеджер, сумма месяца)."""
    rows = (
        await session.execute(
            select(SalesQuote, SalesInquiry.manager_user_id, SalesInquiry.check_in)
            .join(SalesInquiry, SalesInquiry.id == SalesQuote.inquiry_id)
            .where(
                SalesQuote.status == QuoteStatus.ACCEPTED,
                SalesInquiry.department == department,
                SalesInquiry.status.not_in(NOT_COUNTED),
            )
        )
    ).all()
    lines: dict[uuid.UUID, list[SalesQuoteLine]] = defaultdict(list)
    if basis == "stay" and rows:
        for line in await session.scalars(
            select(SalesQuoteLine)
            .where(SalesQuoteLine.quote_id.in_([quote.id for quote, _, _ in rows]))
            .order_by(SalesQuoteLine.position)
        ):
            lines[line.quote_id].append(line)
    result: dict[uuid.UUID, tuple[uuid.UUID | None, Decimal]] = {}
    for quote, manager, check_in in rows:
        amount = _month_part(quote, lines[quote.id], check_in, month, basis, zone)
        if amount:
            result[quote.inquiry_id] = (manager, amount)
    return result


def _month_part(
    quote: SalesQuote,
    lines: list[SalesQuoteLine],
    check_in: date | None,
    month: date,
    basis: Literal["stay", "accepted"],
    zone: tzinfo,
) -> Decimal:
    answered = (quote.answered_at or quote.updated_at).astimezone(zone).date().replace(day=1)
    if basis == "accepted":
        return quote.total if answered == month else _ZERO
    by_month = room_months(lines, [line.amount for line in lines])
    rooms = sum((m.amount for m in by_month), _ZERO)
    # Остальное (зал, питание, услуги) — в месяц заезда или мероприятия.
    rest_month = check_in.replace(day=1) if check_in is not None else answered
    part = next((m.amount for m in by_month if m.month == month), _ZERO)
    return part + (quote.total - rooms if rest_month == month else _ZERO)


async def received_amount(
    session: AsyncSession, department: SalesDepartment, start: datetime, end: datetime
) -> Decimal:
    """«Получено» месяца: подтверждённые распределения к вехам отдела минус возвраты."""
    rows = await session.execute(
        select(SalesPayment.kind, func.sum(SalesReceiptAllocation.amount))
        .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
        .join(SalesInquiry, SalesInquiry.id == SalesPayment.inquiry_id)
        .where(
            SalesInquiry.department == department,
            SalesReceiptAllocation.confirmed_at >= start,
            SalesReceiptAllocation.confirmed_at < end,
        )
        .group_by(SalesPayment.kind)
    )
    total = _ZERO
    for kind, amount in rows:
        total += -(amount or _ZERO) if kind is PaymentKind.REFUND else amount or _ZERO
    return total


async def money_due(
    session: AsyncSession, department: SalesDepartment, month: date, next_month: date, today: date
) -> tuple[Decimal, int, Decimal, int]:
    """(ожидается в месяце, вех; задолженность, вех): неоплаченная подтверждёнными деньгами
    часть вех к получению; срок прошёл — задолженность, иначе — ожидается, если срок в месяце."""
    inquiry_ids = list(
        await session.scalars(
            select(SalesInquiry.id).where(
                SalesInquiry.department == department,
                SalesInquiry.status.not_in(NOT_COUNTED),
                SalesInquiry.id.in_(
                    select(SalesPayment.inquiry_id).where(SalesPayment.kind != PaymentKind.REFUND)
                ),
            )
        )
    )
    payments = [
        p
        for p in await payment_reads(session, inquiry_ids)
        if p.kind is not PaymentKind.REFUND and p.outstanding > 0
    ]
    overdue = [p.outstanding for p in payments if p.due_date < today]
    expected = [p.outstanding for p in payments if max(month, today) <= p.due_date < next_month]
    return sum(expected, _ZERO), len(expected), sum(overdue, _ZERO), len(overdue)
