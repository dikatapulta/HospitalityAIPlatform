"""«Объединить с…» — два запроса об одной продаже (spec 0098 §7, Н-4, #1602).

Остающийся запрос получает всё, что принадлежит продаже: письма, записи общения, задачи,
версии предложения, вехи и поступления, группу со списками гостей и листами, отметки шагов,
которых у него нет, связи с другими запросами. Второй закрывается отказом «Дубль»
(`LOST_REASON_DUPLICATE`, в долю отказов не идёт) и остаётся в базе со своей историей: смены
статуса, передачи и переносы писем — то, что было с ним, а не с остающимся. Отмены нет.

Что делается с каждой таблицей, где есть ссылка на запрос, — `MOVED` и `STAYS`; тест сверяет
их с метаданными: новая таблица без строки здесь — красный тест, а не потерянные строки
(урок #1641). Части, которые не сливаются построчно (номер версии, одна группа на запрос),
переносятся, только когда они есть у одного из двух; есть у обоих — ERR-SALES-010.

Ведёт оба запроса (`work` в отделе); отделы разные, запрос закрыт или обезличен — 010.
Повтор того же объединения возвращает прежний итог (P-8).
"""

from __future__ import annotations

import uuid
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    load_inquiry,
    lock_row,
    merge_refused,
    sales_config,
)
from hospitality.modules.sales.events import SalesInquiryStatusChanged
from hospitality.modules.sales.group_models import SalesGroup, SalesRoomingVersion, SalesSheet
from hospitality.modules.sales.mail_models import SalesMessage
from hospitality.modules.sales.models import (
    OUTBOUND_SOURCES,
    InquiryStatus,
    SalesAvailabilityCheck,
    SalesHandover,
    SalesInquiry,
    SalesMilestone,
    SalesPayment,
)
from hospitality.modules.sales.money_models import SalesReceipt
from hospitality.modules.sales.news_models import SalesNewsItem
from hospitality.modules.sales.quote_models import SalesQuote
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.status_journal import apply_status
from hospitality.modules.sales.steps import is_open
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.task_schemas import DEADLINE_RULES
from hospitality.modules.sales.task_upkeep import rule_key
from hospitality.modules.sales.timeline_models import MergeKind, SalesMerge, SalesNote
from hospitality.modules.sales.timeline_schemas import MergeResult
from hospitality.platform.sales_access import SalesPermission
from hospitality.platform.sales_config import LOST_REASON_DUPLICATE
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Таблица со ссылкой на запрос → что с её строками делает объединение.
MOVED: Final[dict[str, str]] = {
    "sales_messages": "письма — в остающийся запрос",
    "sales_notes": "записи звонков, встреч и показов",
    "sales_tasks": "задачи; открытые задачи правил о самом втором запросе закрываются",
    "sales_receipts": "поступления, пришедшие по второму запросу",
    "sales_news_items": "новость города, из которой создан второй запрос, ведёт к остающемуся",
    "sales_milestones": "отметки шагов, которых у остающегося нет",
    "sales_quotes": "версии предложения — когда их нет у остающегося",
    "sales_payments": "вехи оплаты с распределениями — когда их нет у остающегося",
    "sales_groups": "сроки группы — когда их нет у остающегося",
    "sales_rooming_versions": "версии списка гостей — когда их нет у остающегося",
    "sales_sheets": "листы для служб — когда их нет у остающегося",
    "sales_availability_checks": "«Проверено в PMS» — когда своей отметки нет",
    "sales_inquiries": "связь с запросом другого отдела и «одна группа» переходят к остающемуся",
}
STAYS: Final[dict[str, str]] = {
    "sales_status_changes": "история второго запроса — он остаётся в базе отказом «Дубль»",
    "sales_handovers": "кто вёл второй запрос — его история",
    "sales_message_moves": "переносы писем — история того запроса, где они были",
    "sales_merges": "сам журнал объединений",
}
# Части, где строки обоих запросов не сливаются: номер версии и одна группа на запрос.
_WHOLE: Final[tuple[tuple[str, type[Any]], ...]] = (
    ("sales_quotes", SalesQuote),
    ("sales_payments", SalesPayment),
    ("sales_groups", SalesGroup),
    ("sales_rooming_versions", SalesRoomingVersion),
    ("sales_sheets", SalesSheet),
)
_ROWS: Final[tuple[tuple[str, type[Any]], ...]] = (
    ("sales_messages", SalesMessage),
    ("sales_notes", SalesNote),
    ("sales_tasks", SalesTask),
    ("sales_receipts", SalesReceipt),
    ("sales_news_items", SalesNewsItem),
)
# Задачи правил, у которых предмет — сам запрос: второй закрыт, их условие ушло.
_OWN_RULES: Final = (TaskRule.FIRST_REPLY, TaskRule.UNASSIGNED, TaskRule.CLOSE_SETTLEMENT)
# У задачи срока группы id запроса — в ключе (`task_schemas.deadline_key`): перенесённая
# осталась бы рядом с той, что проход поставит остающемуся по тому же сроку.
_DEADLINE_RULES: Final = tuple(DEADLINE_RULES.values())
_FILLED: Final = (
    "client_id",
    "payer_client_id",
    "recipient_client_id",
    "rooms_count",
    "guests_count",
    "linked_inquiry_id",
    "same_group_id",
)


async def _count(session: AsyncSession, model: type[Any], inquiry_id: uuid.UUID) -> int:
    found = await session.scalar(
        select(func.count()).select_from(model).where(model.inquiry_id == inquiry_id)
    )
    return int(found or 0)


async def _update(
    session: AsyncSession, model: Any, *where: ColumnElement[bool], **values: Any
) -> int:
    result = await session.execute(update(model).where(*where).values(**values))
    return cast("CursorResult[Any]", result).rowcount or 0


def _check_pair(kept: SalesInquiry, merged: SalesInquiry) -> None:
    if kept.department is not merged.department:
        raise merge_refused("Inquiries of different departments are not merged")
    for row in (kept, merged):
        if not is_open(row.status):
            raise merge_refused(f"Inquiry П-{row.number} is {row.status.value}")
        if row.anonymized_at is not None:
            raise merge_refused(f"Inquiry П-{row.number} feed is anonymized")


async def _check_whole_parts(
    session: AsyncSession, kept_id: uuid.UUID, merged_id: uuid.UUID
) -> None:
    both = [
        table
        for table, model in _WHOLE
        if await _count(session, model, kept_id) and await _count(session, model, merged_id)
    ]
    if both:
        raise merge_refused(f"Both inquiries have {', '.join(both)}")


def _fill(kept: SalesInquiry, merged: SalesInquiry) -> None:
    """Пустое поле шапки остающегося берёт значение второго; заполненное не трогается."""
    for field in _FILLED:
        if getattr(kept, field) is None and getattr(merged, field) is not None:
            setattr(kept, field, getattr(merged, field))
    if kept.contact_id is None and merged.client_id == kept.client_id:
        kept.contact_id = merged.contact_id
    if kept.check_in is None and kept.check_out is None:
        kept.check_in, kept.check_out = merged.check_in, merged.check_out
    replies = [at for at in (kept.first_reply_at, merged.first_reply_at) if at is not None]
    kept.first_reply_at = min(replies) if replies else None
    outbound = kept.source in OUTBOUND_SOURCES and merged.source not in OUTBOUND_SOURCES
    if outbound and kept.first_reply_at is None:
        # Отдел нашёл клиента сам, а во втором запросе клиент написал и ждёт: норма первого
        # ответа идёт от его обращения, иначе она пропала бы вместе со вторым запросом.
        kept.source, kept.received_at = merged.source, merged.received_at
    kept.not_same_group_ids = sorted(
        {*kept.not_same_group_ids, *merged.not_same_group_ids} - {kept.id, merged.id}
    )
    kept.kept_in_sales = kept.kept_in_sales or merged.kept_in_sales
    if kept.linked_inquiry_id == merged.id:
        kept.linked_inquiry_id = None


async def _move(session: AsyncSession, kept: SalesInquiry, merged: SalesInquiry) -> dict[str, int]:
    """Перенести строки второго запроса; вернуть `{таблица: строк}` без нулей."""
    now = utc_now()
    await _update(
        session,
        SalesTask,
        or_(
            SalesTask.rule_key.in_([rule_key(rule, merged.id) for rule in _OWN_RULES]),
            and_(SalesTask.inquiry_id == merged.id, SalesTask.rule.in_(_DEADLINE_RULES)),
        ),
        SalesTask.done_at.is_(None),
        done_at=now,
    )
    moved: dict[str, int] = {}
    for table, model in (*_ROWS, *_WHOLE):
        moved[table] = await _update(
            session, model, model.inquiry_id == merged.id, inquiry_id=kept.id
        )
    kept_keys = select(SalesMilestone.key).where(SalesMilestone.inquiry_id == kept.id)
    moved["sales_milestones"] = await _update(
        session,
        SalesMilestone,
        SalesMilestone.inquiry_id == merged.id,
        SalesMilestone.key.not_in(kept_keys),
        inquiry_id=kept.id,
    )
    if not await _count(session, SalesAvailabilityCheck, kept.id):
        moved["sales_availability_checks"] = await _update(
            session,
            SalesAvailabilityCheck,
            SalesAvailabilityCheck.inquiry_id == merged.id,
            inquiry_id=kept.id,
        )
    moved["sales_inquiries"] = await _update(
        session,
        SalesInquiry,
        SalesInquiry.linked_inquiry_id == merged.id,
        SalesInquiry.id != kept.id,
        linked_inquiry_id=kept.id,
    )
    if kept.showroom_request_id is None and merged.showroom_request_id is not None:
        showroom_request_id, merged.showroom_request_id = merged.showroom_request_id, None
        await session.flush()  # строка витрины — одна на запрос (UNIQUE)
        kept.showroom_request_id = showroom_request_id
    return {table: count for table, count in moved.items() if count}


async def _repeat(
    session: AsyncSession, kept_id: uuid.UUID, merged_id: uuid.UUID
) -> MergeResult | None:
    done = await session.scalar(
        select(SalesMerge).where(
            SalesMerge.kept_inquiry_id == kept_id, SalesMerge.merged_inquiry_id == merged_id
        )
    )
    if done is None:
        return None
    return MergeResult(kept_id=kept_id, merged_id=merged_id, moved=dict(done.moved))


async def merge_inquiries(
    actor: SalesActor, kept_id: uuid.UUID, merged_id: uuid.UUID
) -> MergeResult:
    """«Объединить с П-{n}»: всё второго — в `kept_id`, второй — отказ «Дубль»."""
    await sales_config(actor)
    if kept_id == merged_id:
        raise merge_refused("An inquiry is not merged with itself")
    async with session_scope() as session:
        for key in sorted((kept_id, merged_id)):
            await lock_row(session, SalesInquiry.id, key)
        kept = await load_inquiry(session, actor, kept_id, edit=True)
        merged = await load_inquiry(session, actor, merged_id, edit=True)
        if (repeat := await _repeat(session, kept_id, merged_id)) is not None:
            return repeat
        _check_pair(kept, merged)
        await _check_whole_parts(session, kept.id, merged.id)
        moved = await _move(session, kept, merged)
        _fill(kept, merged)
        behalf = actor.on_behalf_of(SalesPermission.WORK, kept.department)
        if kept.manager_user_id is None and merged.manager_user_id is not None:
            # Ничей запрос получает менеджера второго — строкой передачи, как «Назначить».
            kept.manager_user_id = merged.manager_user_id
            session.add(
                SalesHandover(
                    inquiry_id=kept.id,
                    to_user_id=merged.manager_user_id,
                    by_user_id=actor.user_id,
                    on_behalf_of_user_id=behalf,
                )
            )
        previous = apply_status(
            session,
            merged,
            InquiryStatus.LOST,
            lost_reason=LOST_REASON_DUPLICATE,
            by_user_id=actor.user_id,
            on_behalf_of_user_id=behalf,
            now=utc_now(),
        )
        session.add(
            SalesMerge(
                kind=MergeKind.INQUIRY,
                kept_inquiry_id=kept.id,
                merged_inquiry_id=merged.id,
                moved=moved,
                by_user_id=actor.user_id,
                on_behalf_of_user_id=behalf,
            )
        )
        await session.flush()
        await publish(
            session,
            SalesInquiryStatusChanged(
                inquiry_id=merged.id,
                from_status=previous,
                to_status=InquiryStatus.LOST,
                lost_reason=LOST_REASON_DUPLICATE,
            ),
        )
        department = kept.department
    logger.info(
        "sales.inquiries_merged",
        kept_inquiry_id=str(kept_id),
        merged_inquiry_id=str(merged_id),
        moved=moved,
        **acting(actor, department),
    )
    return MergeResult(kept_id=kept_id, merged_id=merged_id, moved=moved)
