"""Подсказки по поступлению (spec 0107 §4): к какой вехе отнести и не повтор ли это.

Подсказка — одна строка с кнопкой, а не действие: оплата по ссылке → веха этой ссылки; номер
счёта вехи в назначении платежа → веха этого счёта; иначе БИН/ИИН плательщика сделки и точная
сумма — веха с таким остатком.
Повтор между источниками: поступление другого источника с той же суммой и направлением,
дата ±`receipt_match_days`, тот же запрос или тот же БИН/ИИН плательщика, и человек ещё не
ответил «Это другое». Пока такой кандидат есть, распределение не подтверждается (042).
Подсказка называет запрос, только если сотрудник видит его отдел.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.payments import api as payments_api
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.models import (
    PaymentKind,
    SalesInquiry,
    SalesPayment,
)
from hospitality.modules.sales.money_models import (
    ReceiptDirection,
    ReceiptSource,
    ReceiptState,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.money_schemas import (
    AllocationHint,
    AllocationRead,
    DuplicateCandidate,
    HintReason,
    ReceiptRead,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesDepartment

_WORD = r"[0-9A-Za-zА-Яа-яЁё]"


async def receipt_inquiries(
    session: AsyncSession, receipts: Sequence[SalesReceipt]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Запросы поступлений: по которому пришло и к вехам которых отнесено."""
    found: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for receipt in receipts:
        if receipt.inquiry_id is not None:
            found[receipt.id].add(receipt.inquiry_id)
    if receipts:
        rows = await session.execute(
            select(SalesReceiptAllocation.receipt_id, SalesPayment.inquiry_id)
            .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
            .where(SalesReceiptAllocation.receipt_id.in_([r.id for r in receipts]))
        )
        for receipt_id, inquiry_id in rows:
            found[receipt_id].add(inquiry_id)
    return found


async def receipt_departments(session: AsyncSession, receipt: SalesReceipt) -> set[SalesDepartment]:
    """Отделы поступления; пусто — «Без запроса»."""
    inquiry_ids = (await receipt_inquiries(session, [receipt])).get(receipt.id, set())
    if not inquiry_ids:
        return set()
    return set(
        await session.scalars(
            select(SalesInquiry.department).where(SalesInquiry.id.in_(inquiry_ids))
        )
    )


async def find_duplicates(
    session: AsyncSession, receipt: SalesReceipt, match_days: int
) -> list[SalesReceipt]:
    """Возможные повторы из другого источника, на которые человек ещё не ответил."""
    if receipt.state is not ReceiptState.RECEIVED:
        return []
    window = timedelta(days=match_days)
    candidates = [
        candidate
        for candidate in await session.scalars(
            select(SalesReceipt)
            .where(
                SalesReceipt.id != receipt.id,
                SalesReceipt.source != receipt.source,
                SalesReceipt.direction == receipt.direction,
                SalesReceipt.state == ReceiptState.RECEIVED,
                SalesReceipt.amount == receipt.amount,
                SalesReceipt.received_on.between(
                    receipt.received_on - window, receipt.received_on + window
                ),
            )
            .order_by(SalesReceipt.received_on, SalesReceipt.created_at)
        )
        if candidate.id not in receipt.not_same_receipt_ids
        and receipt.id not in candidate.not_same_receipt_ids
    ]
    if not candidates:
        return []
    inquiries = await receipt_inquiries(session, [receipt, *candidates])
    own = inquiries.get(receipt.id, set())
    return [
        candidate
        for candidate in candidates
        if own & inquiries.get(candidate.id, set())
        or (receipt.payer_bin_iin is not None and receipt.payer_bin_iin == candidate.payer_bin_iin)
    ]


def _mentions(purpose: str, number: str) -> bool:
    """Номер счёта стоит в назначении отдельным словом: «счёт 12» — не «счёт 123»."""
    return re.search(rf"(?<!{_WORD}){re.escape(number)}(?!{_WORD})", purpose) is not None


async def _left_on(
    session: AsyncSession, payments: Iterable[SalesPayment]
) -> dict[uuid.UUID, Decimal]:
    """Сколько ещё можно отнести к вехе: сумма минус уже отнесённое."""
    rows = list(payments)
    allocated: dict[uuid.UUID, Decimal] = {
        key: value
        for key, value in await session.execute(
            select(SalesReceiptAllocation.payment_id, func.sum(SalesReceiptAllocation.amount))
            .where(SalesReceiptAllocation.payment_id.in_([p.id for p in rows]))
            .group_by(SalesReceiptAllocation.payment_id)
        )
    }
    return {p.id: p.amount - allocated.get(p.id, Decimal(0)) for p in rows}


def link_payment_id(receipt: SalesReceipt) -> uuid.UUID | None:
    """Платёж журнала `payments`, из которого пришло это поступление «в»; иначе None."""
    if receipt.source is not ReceiptSource.PROVIDER or receipt.direction is ReceiptDirection.OUT:
        return None
    try:
        return uuid.UUID(receipt.external_id or "")
    except ValueError:
        return None


async def _link_payment(receipt: SalesReceipt) -> payments_api.PaymentRead | None:
    link_id = link_payment_id(receipt)
    return await payments_api.get_payment(link_id) if link_id is not None else None


def _returned(payment: payments_api.PaymentRead) -> bool:
    return 0 < payment.paid_minor <= payment.refunded_minor


async def returned_by_link(receipt: SalesReceipt) -> bool:
    """Оплату по ссылке провайдер вернул целиком: относить нечего, задача и строка «Новых
    поступлений» уходят."""
    payment = await _link_payment(receipt)
    return payment is not None and _returned(payment)


async def suggest_allocation(session: AsyncSession, receipt: SalesReceipt) -> AllocationHint | None:
    unallocated = receipt.amount - receipt.allocated_amount
    if receipt.state is not ReceiptState.RECEIVED or unallocated <= 0:
        return None
    refund = receipt.direction is ReceiptDirection.OUT
    kind_filter = (
        SalesPayment.kind == PaymentKind.REFUND
        if refund
        else SalesPayment.kind != PaymentKind.REFUND
    )
    open_inquiry = SalesInquiry.status.not_in(FINAL_STATUSES)
    if not refund:
        kind_filter = kind_filter & open_inquiry
    base = (
        select(SalesPayment, SalesInquiry.number)
        .join(SalesInquiry, SalesInquiry.id == SalesPayment.inquiry_id)
        .where(kind_filter)
        .order_by(SalesPayment.due_date, SalesPayment.created_at)
    )
    candidates: list[tuple[SalesPayment, int, HintReason]] = []
    link = await _link_payment(receipt)
    if link is not None:
        if _returned(link):
            return None
        rows = await session.execute(base.where(SalesPayment.id == link.reference_id))
        candidates = [(payment, number, HintReason.PAYMENT_LINK) for payment, number in rows]
    if not candidates and receipt.purpose:
        rows = await session.execute(
            base.where(
                SalesPayment.invoice_number.is_not(None),
                func.strpos(receipt.purpose, SalesPayment.invoice_number) > 0,
            )
        )
        candidates = [
            (payment, number, HintReason.INVOICE_NUMBER)
            for payment, number in rows
            if payment.invoice_number and _mentions(receipt.purpose, payment.invoice_number)
        ]
    if not candidates and receipt.payer_bin_iin:
        payer = func.coalesce(SalesInquiry.payer_client_id, SalesInquiry.client_id)
        rows = await session.execute(
            base.join(SalesClient, SalesClient.id == payer).where(
                SalesClient.bin_iin == receipt.payer_bin_iin
            )
        )
        candidates = [(payment, number, HintReason.PAYER_AND_AMOUNT) for payment, number in rows]
    left = await _left_on(session, [payment for payment, _, _ in candidates])
    for payment, number, reason in candidates:
        rest = left[payment.id]
        exact = reason is not HintReason.PAYER_AND_AMOUNT or rest == unallocated
        if rest > 0 and exact:
            return AllocationHint(
                payment_id=payment.id,
                inquiry_id=payment.inquiry_id,
                inquiry_number=number,
                amount=min(rest, unallocated),
                reason=reason,
            )
    return None


async def build_receipt_read(
    session: AsyncSession, actor: SalesActor, receipt: SalesReceipt, config: TenantConfig
) -> ReceiptRead:
    allocations = [
        AllocationRead.model_validate(allocation).model_copy(
            update={"inquiry_id": inquiry_id, "inquiry_number": number, "payment_kind": kind}
        )
        for allocation, kind, inquiry_id, number in await session.execute(
            select(SalesReceiptAllocation, SalesPayment.kind, SalesInquiry.id, SalesInquiry.number)
            .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
            .join(SalesInquiry, SalesInquiry.id == SalesPayment.inquiry_id)
            .where(SalesReceiptAllocation.receipt_id == receipt.id)
            .order_by(SalesReceiptAllocation.allocated_at)
        )
    ]
    hint = await suggest_allocation(session, receipt)
    if hint is not None:
        department = await session.scalar(
            select(SalesInquiry.department).where(SalesInquiry.id == hint.inquiry_id)
        )
        if department is None or not actor.can_view(department):
            hint = None
    duplicates = await find_duplicates(session, receipt, config.sales.receipt_match_days)
    return ReceiptRead.model_validate(receipt).model_copy(
        update={
            "allocations": allocations,
            "hint": hint,
            "possible_duplicates": [
                DuplicateCandidate(
                    receipt_id=d.id, source=d.source, received_on=d.received_on, amount=d.amount
                )
                for d in duplicates
            ],
        }
    )
