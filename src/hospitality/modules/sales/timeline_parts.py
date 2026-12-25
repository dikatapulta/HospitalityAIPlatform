"""Строки ленты из частей раздела, у которых своя жизнь (Н-4): задачи (#1514), версии
предложения (spec 0106), списки гостей и листы для служб (#1515), поступления и подтверждения
оплаты (spec 0107). Каждая функция читает свою таблицу в сессии `timeline.py` и не пишет.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.group_models import SalesRoomingVersion, SalesSheet
from hospitality.modules.sales.models import SalesInquiry, SalesPayment
from hospitality.modules.sales.money_models import (
    ReceiptState,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tasks import task_label
from hospitality.modules.sales.timeline_schemas import QuoteEvent, TimelineEntry, TimelineKind

_ANSWERS = (QuoteStatus.ACCEPTED, QuoteStatus.DECLINED)


async def task_entries(session: AsyncSession, inquiry: SalesInquiry) -> list[TimelineEntry]:
    """Задача поставлена; задача сделана (без автора — условие правила ушло само)."""
    entries = []
    for row in await session.scalars(select(SalesTask).where(SalesTask.inquiry_id == inquiry.id)):
        label = task_label(row)
        entries.append(
            TimelineEntry(
                kind=TimelineKind.TASK,
                at=row.created_at,
                user_id=row.created_by_user_id,
                on_behalf_of_user_id=row.on_behalf_of_user_id,
                to_user_id=row.assignee_user_id,
                text=label,
                task_id=row.id,
                due_at=row.due_at,
            )
        )
        if row.done_at is not None:
            entries.append(
                TimelineEntry(
                    kind=TimelineKind.TASK_DONE,
                    at=row.done_at,
                    user_id=row.done_by_user_id,
                    text=label,
                    task_id=row.id,
                )
            )
    return entries


def _quote_entry(
    row: SalesQuote, event: QuoteEvent, user_id: uuid.UUID | None, at: datetime | None
) -> TimelineEntry | None:
    if at is None:
        return None
    answered = event is QuoteEvent.ANSWERED and row.status in _ANSWERS
    return TimelineEntry(
        kind=TimelineKind.QUOTE,
        at=at,
        user_id=user_id,
        version=row.version,
        quote_event=event,
        quote_status=row.status if answered else None,
    )


async def quote_entries(session: AsyncSession, inquiry: SalesInquiry) -> list[TimelineEntry]:
    """Шаги версий, у которых есть время: создана, на утверждение, утверждена, возвращена,
    отправлена, ответ клиента. «Истекла» и «заменена» времени не хранят — видны в разделе
    предложения."""
    entries: list[TimelineEntry] = []
    for row in await session.scalars(select(SalesQuote).where(SalesQuote.inquiry_id == inquiry.id)):
        steps = (
            (QuoteEvent.CREATED, row.created_by_user_id, row.created_at),
            (QuoteEvent.SUBMITTED, None, row.submitted_at),
            (QuoteEvent.APPROVED, row.approved_by_user_id, row.approved_at),
            (QuoteEvent.RETURNED, row.returned_by_user_id, row.returned_at),
            (QuoteEvent.SENT, row.sent_by_user_id, row.sent_at),
            (QuoteEvent.ANSWERED, row.answered_by_user_id, row.answered_at),
        )
        entries.extend(
            entry
            for event, user_id, at in steps
            if (entry := _quote_entry(row, event, user_id, at)) is not None
        )
    return entries


async def group_entries(session: AsyncSession, inquiry: SalesInquiry) -> list[TimelineEntry]:
    """Версии списка гостей (сколько строк) и версии листа для служб — без имён гостей."""
    versions = await session.scalars(
        select(SalesRoomingVersion).where(SalesRoomingVersion.inquiry_id == inquiry.id)
    )
    entries = [
        TimelineEntry(
            kind=TimelineKind.ROOMING,
            at=row.created_at,
            user_id=row.created_by_user_id,
            version=row.version,
            rows_count=row.rows_count,
        )
        for row in versions
    ]
    sheets = await session.scalars(select(SalesSheet).where(SalesSheet.inquiry_id == inquiry.id))
    entries.extend(
        TimelineEntry(
            kind=TimelineKind.SHEET,
            at=row.sent_at,
            user_id=row.sent_by_user_id,
            on_behalf_of_user_id=row.on_behalf_of_user_id,
            version=row.version,
        )
        for row in sheets
    )
    return entries


async def money_entries(session: AsyncSession, inquiry: SalesInquiry) -> list[TimelineEntry]:
    """Поступления запроса — пришедшие по нему и отнесённые к его вехам («Не наша» и повтор —
    не его деньги), и подтверждения оплаты его вех. Без плательщика и назначения."""
    payments = select(SalesPayment.id).where(SalesPayment.inquiry_id == inquiry.id)
    allocated = select(SalesReceiptAllocation.receipt_id).where(
        SalesReceiptAllocation.payment_id.in_(payments)
    )
    receipts = await session.scalars(
        select(SalesReceipt).where(
            SalesReceipt.state == ReceiptState.RECEIVED,
            or_(SalesReceipt.inquiry_id == inquiry.id, SalesReceipt.id.in_(allocated)),
        )
    )
    entries = [
        TimelineEntry(
            kind=TimelineKind.RECEIPT,
            at=row.created_at,
            user_id=row.created_by_user_id,
            amount=row.amount,
            receipt_direction=row.direction,
            receipt_source=row.source,
        )
        for row in receipts
    ]
    confirmed = await session.scalars(
        select(SalesReceiptAllocation).where(
            SalesReceiptAllocation.payment_id.in_(payments),
            SalesReceiptAllocation.confirmed_at.is_not(None),
        )
    )
    entries.extend(
        TimelineEntry(
            kind=TimelineKind.PAYMENT_CONFIRMED,
            at=row.confirmed_at,
            user_id=row.confirmed_by_user_id,
            on_behalf_of_user_id=row.on_behalf_of_user_id,
            amount=row.amount,
        )
        for row in confirmed
        if row.confirmed_at is not None
    )
    return entries
