"""Лента запроса (spec 0098 §7, Н-4, #1602): все записи всех частей раздела по времени.

Своей таблицы-ленты нет: строки читаются из таблиц частей — запрос записан, смены статуса,
передачи, отметки шагов, письма и их переносы, записи общения, задачи, версии предложения,
списки гостей и листы для служб, поступления и подтверждения оплаты, объединения дублей. Так
письмо, задача или поступление не живут двумя копиями, и часть, которую завела другая задача,
не теряется: каждая таблица со ссылкой на запрос названа в `IN_TIMELINE` или в
`NOT_IN_TIMELINE` с причиной — тест сверяет это с метаданными (урок #1641).

Ленту видит тот, кто ведёт отдел запроса (`work`): в ней переписка и записи разговоров, а их
«смотрит» и бухгалтер не читают (spec 0108 §3) — им 006. Заметку преемнику и тексты писем
расшифровывает только чтение ленты; чтение в лог не пишется, как и чтение переписки.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import load_inquiry, sales_config
from hospitality.modules.sales.assignment import list_handovers
from hospitality.modules.sales.mail_feed import SUBJECT_COLUMN, message_moves, unseal
from hospitality.modules.sales.mail_models import SalesMessage
from hospitality.modules.sales.models import SalesInquiry, SalesMilestone
from hospitality.modules.sales.notes import notes_of
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.timeline_models import SalesMerge, SalesStatusChange
from hospitality.modules.sales.timeline_parts import (
    group_entries,
    money_entries,
    quote_entries,
    task_entries,
)
from hospitality.modules.sales.timeline_schemas import Timeline, TimelineEntry, TimelineKind
from hospitality.shared.db import session_scope

# Таблица со ссылкой на запрос → вид строки ленты. Новая таблица раздела со ссылкой на запрос
# попадает сюда или в NOT_IN_TIMELINE — иначе тест ленты красный.
IN_TIMELINE: Final[dict[str, TimelineKind]] = {
    "sales_inquiries": TimelineKind.RECEIVED,
    "sales_status_changes": TimelineKind.STATUS,
    "sales_handovers": TimelineKind.HANDOVER,
    "sales_milestones": TimelineKind.MILESTONE,
    "sales_messages": TimelineKind.LETTER,
    "sales_message_moves": TimelineKind.MOVE,
    "sales_notes": TimelineKind.NOTE,
    "sales_tasks": TimelineKind.TASK,
    "sales_quotes": TimelineKind.QUOTE,
    "sales_rooming_versions": TimelineKind.ROOMING,
    "sales_sheets": TimelineKind.SHEET,
    "sales_receipts": TimelineKind.RECEIPT,
    "sales_payments": TimelineKind.PAYMENT_CONFIRMED,
    "sales_merges": TimelineKind.MERGE,
}
NOT_IN_TIMELINE: Final[dict[str, str]] = {
    "sales_groups": "сроки группы — даты, а не события; видны в разделе «Группа» карточки",
    "sales_availability_checks": "«Проверено в PMS» — состояние расчёта, видно у предложения",
    "sales_news_items": "новость живёт 90 дней; откуда запрос, говорит источник «Новости»",
}


def _received(row: SalesInquiry) -> TimelineEntry:
    return TimelineEntry(
        kind=TimelineKind.RECEIVED,
        at=row.received_at,
        user_id=row.created_by_user_id,
        source=row.source,
    )


async def _statuses(session: AsyncSession, row: SalesInquiry) -> list[TimelineEntry]:
    changes = await session.scalars(
        select(SalesStatusChange).where(SalesStatusChange.inquiry_id == row.id)
    )
    return [
        TimelineEntry(
            kind=TimelineKind.STATUS,
            at=item.changed_at,
            user_id=item.by_user_id,
            on_behalf_of_user_id=item.on_behalf_of_user_id,
            from_status=item.from_status,
            to_status=item.to_status,
            lost_reason=item.lost_reason,
        )
        for item in changes
    ]


async def _milestones(session: AsyncSession, row: SalesInquiry) -> list[TimelineEntry]:
    marks = await session.scalars(select(SalesMilestone).where(SalesMilestone.inquiry_id == row.id))
    return [
        TimelineEntry(
            kind=TimelineKind.MILESTONE,
            at=item.marked_at,
            user_id=item.marked_by_user_id,
            milestone_key=item.key,
            milestone_value=item.value,
        )
        for item in marks
    ]


async def _letters(session: AsyncSession, row: SalesInquiry) -> list[TimelineEntry]:
    """Письма запроса — тема, направление и исход отправки; текст — в разделе «Переписка»."""
    letters = await session.scalars(select(SalesMessage).where(SalesMessage.inquiry_id == row.id))
    entries = [
        TimelineEntry(
            kind=TimelineKind.LETTER,
            at=item.occurred_at,
            user_id=item.created_by_user_id,
            on_behalf_of_user_id=item.on_behalf_of_user_id,
            message_id=item.id,
            direction=item.direction,
            delivery=item.delivery,
            text=unseal(item.subject_ciphertext, item.id, SUBJECT_COLUMN),
        )
        for item in letters
    ]
    for move in await message_moves(session, row.id):
        away = move.from_inquiry_id == row.id
        entries.append(
            TimelineEntry(
                kind=TimelineKind.MOVE,
                at=move.created_at,
                user_id=move.by_user_id,
                on_behalf_of_user_id=move.on_behalf_of_user_id,
                message_id=move.message_id,
                other_inquiry_id=move.to_inquiry_id if away else move.from_inquiry_id,
                other_inquiry_number=move.to_number if away else move.from_number,
                away=away,
            )
        )
    return entries


async def _notes(session: AsyncSession, row: SalesInquiry) -> list[TimelineEntry]:
    return [
        TimelineEntry(
            kind=TimelineKind.NOTE,
            at=note.happened_at,
            user_id=note.created_by_user_id,
            on_behalf_of_user_id=note.on_behalf_of_user_id,
            note=note,
            task_id=note.promise_task_id,
        )
        for note in await notes_of(session, row.id)
    ]


async def _merges(session: AsyncSession, row: SalesInquiry) -> list[TimelineEntry]:
    """«Объединён с П-{n}»: в остающемся — что перенесено, в ушедшем — куда."""
    merges = list(
        await session.scalars(
            select(SalesMerge).where(
                or_(SalesMerge.kept_inquiry_id == row.id, SalesMerge.merged_inquiry_id == row.id)
            )
        )
    )
    others = {
        merge.merged_inquiry_id if merge.kept_inquiry_id == row.id else merge.kept_inquiry_id
        for merge in merges
    }
    numbers = {
        item.id: item.number
        for item in await session.execute(
            select(SalesInquiry.id, SalesInquiry.number).where(SalesInquiry.id.in_(others))
        )
    }
    entries = []
    for merge in merges:
        away = merge.merged_inquiry_id == row.id
        other = merge.kept_inquiry_id if away else merge.merged_inquiry_id
        entries.append(
            TimelineEntry(
                kind=TimelineKind.MERGE,
                at=merge.created_at,
                user_id=merge.by_user_id,
                on_behalf_of_user_id=merge.on_behalf_of_user_id,
                other_inquiry_id=other,
                other_inquiry_number=numbers.get(other) if other else None,
                away=away,
                moved={key: int(value) for key, value in merge.moved.items()},
            )
        )
    return entries


_SOURCES: Final = (
    _statuses,
    _milestones,
    _letters,
    _notes,
    _merges,
    task_entries,
    quote_entries,
    group_entries,
    money_entries,
)


async def inquiry_timeline(actor: SalesActor, inquiry_id: uuid.UUID) -> Timeline:
    """Лента запроса — новые сверху. Без `work` в отделе запроса — 006, чужое — 001."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        entries = [_received(row)]
        for source in _SOURCES:
            entries.extend(await source(session, row))
    for handover in await list_handovers(actor, inquiry_id):
        entries.append(
            TimelineEntry(
                kind=TimelineKind.HANDOVER,
                at=handover.created_at,
                user_id=handover.by_user_id,
                on_behalf_of_user_id=handover.on_behalf_of_user_id,
                from_user_id=handover.from_user_id,
                to_user_id=handover.to_user_id,
                text=handover.note,
            )
        )
    entries.sort(key=lambda entry: entry.at, reverse=True)
    return Timeline(inquiry_id=inquiry_id, entries=entries)
