"""Разбор «Входящих без запроса» и перенос письма (spec 0098 §7).

У письма во «Входящих» три кнопки: «Создать запрос» — новый запрос «П-{n}» с источником «Почта»,
его ведёт нажавший; «К запросу…» — в выбранный запрос; «Не запрос» — письмо уходит из списка
и удаляется через 30 дней (spec 0108 §5). «Перенести в запрос…» у письма запроса — в другой
запрос или обратно во «Входящие». Каждое перемещение — строка `sales_message_moves`,
«Перенесено {кем, когда}» в лентах обоих запросов. Переносят только входящие: исходящее
отправлено из своего запроса. Нужна `work` в отделе, откуда письмо уходит, и куда приходит.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    load_inquiry,
    not_found,
    require_edit,
    sales_config,
)
from hospitality.modules.sales.mail_feed import (
    SUBJECT_COLUMN,
    load_message,
    message_read,
    require_live_feed,
    unseal,
)
from hospitality.modules.sales.mail_models import MessageDirection, SalesMessage, SalesMessageMove
from hospitality.modules.sales.mail_routing import NO_SUBJECT_SUMMARY
from hospitality.modules.sales.mail_schemas import InboxInquiry, MessageRead
from hospitality.modules.sales.models import InquirySource, SalesInquiry
from hospitality.modules.sales.schemas import InquiryCreate, SalesActor
from hospitality.modules.sales.service import _insert, derive_kind
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_inquiry

logger = get_logger(module=__name__)

_NUMBER_CONSTRAINT: Final = "uq_sales_inquiries_number"
_MAX_NUMBER_ATTEMPTS: Final = 5


def _require_incoming(row: SalesMessage) -> None:
    if row.direction is not MessageDirection.IN:
        raise invalid_transition("Only an incoming letter is moved")
    if row.dismissed_at is not None:
        raise invalid_transition("Letter is marked as not an inquiry")


def _require_inbox(row: SalesMessage) -> None:
    _require_incoming(row)
    if row.inquiry_id is not None:
        raise invalid_transition("Letter is already in an inquiry")


async def _move(
    session: AsyncSession,
    actor: SalesActor,
    row: SalesMessage,
    to_inquiry_id: uuid.UUID | None,
    behalf: uuid.UUID | None,
) -> None:
    session.add(
        SalesMessageMove(
            message_id=row.id,
            from_inquiry_id=row.inquiry_id,
            to_inquiry_id=to_inquiry_id,
            by_user_id=actor.user_id,
            on_behalf_of_user_id=behalf,
        )
    )
    row.inquiry_id = to_inquiry_id


async def create_inquiry_from_message(
    actor: SalesActor, message_id: uuid.UUID, data: InboxInquiry
) -> MessageRead:
    """«Создать запрос»: запрос отдела ящика, ведёт нажавший; письмо — в его ленту."""
    config = await sales_config(actor)
    for attempt in range(_MAX_NUMBER_ATTEMPTS):
        try:
            async with session_scope() as session:
                row = await load_message(session, actor, message_id, for_update=True)
                _require_inbox(row)
                behalf = require_edit(actor, row.department)
                subject = unseal(row.subject_ciphertext, row.id, SUBJECT_COLUMN) or ""
                create = InquiryCreate(
                    department=row.department,
                    source=InquirySource.MAIL,
                    summary=(data.summary or subject.strip() or NO_SUBJECT_SUMMARY)[:500],
                    client_id=data.client_id,
                    contact_id=data.contact_id,
                    received_at=row.occurred_at,
                )
                kind = derive_kind(row.department, None, None, config.sales)
                inquiry = await _insert(session, actor, create, kind=kind, manager_id=actor.user_id)
                await _move(session, actor, row, inquiry.id, behalf)
                read = message_read(row)
                number, department = inquiry.number, inquiry.department
        except IntegrityError as error:
            if _NUMBER_CONSTRAINT not in str(error) or attempt == _MAX_NUMBER_ATTEMPTS - 1:
                raise
            continue
        record_sales_inquiry(department.value, InquirySource.MAIL.value)
        logger.info(
            "sales.inquiry_created_from_mail",
            message_id=str(message_id),
            inquiry_id=str(read.inquiry_id),
            number=number,
            **acting(actor, department),
        )
        return read
    raise AssertionError("unreachable: цикл выше либо возвращает, либо пробрасывает")


async def find_inquiry_id(actor: SalesActor, number: int) -> uuid.UUID:
    """«К запросу…» по номеру «П-{n}»: запрос, который сотрудник видит; иначе 001."""
    await sales_config(actor)
    async with session_scope() as session:
        inquiry_id = await session.scalar(
            select(SalesInquiry.id).where(SalesInquiry.number == number)
        )
        if inquiry_id is None:
            raise not_found()
        await load_inquiry(session, actor, inquiry_id)
    return inquiry_id


async def move_message(
    actor: SalesActor, message_id: uuid.UUID, inquiry_id: uuid.UUID | None
) -> MessageRead:
    """«К запросу…» и «Перенести в запрос…»; `inquiry_id` None — обратно во «Входящие».
    Тот же запрос — ничего не меняется (P-8)."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_message(session, actor, message_id, for_update=True)
        _require_incoming(row)
        if row.inquiry_id == inquiry_id:
            return message_read(row)
        if row.inquiry_id is not None:
            source = await load_inquiry(session, actor, row.inquiry_id, edit=True)
            behalf = require_edit(actor, source.department)
        else:
            behalf = require_edit(actor, row.department)
        if inquiry_id is not None:
            target = await load_inquiry(session, actor, inquiry_id, edit=True)
            behalf = require_edit(actor, target.department) or behalf
            require_live_feed(target)
        await _move(session, actor, row, inquiry_id, behalf)
        read = message_read(row)
    logger.info(
        "sales.mail_moved",
        message_id=str(message_id),
        to_inquiry_id=str(inquiry_id) if inquiry_id else None,
        **acting(actor, read.department),
    )
    return read


async def dismiss_message(actor: SalesActor, message_id: uuid.UUID) -> MessageRead:
    """«Не запрос»: письмо уходит из «Входящих»; уже отмечено — прежняя отметка (P-8)."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_message(session, actor, message_id, for_update=True)
        if row.dismissed_at is None:
            _require_inbox(row)
            require_edit(actor, row.department)
            row.dismissed_at = utc_now()
            row.dismissed_by_user_id = actor.user_id
        read = message_read(row)
    logger.info(
        "sales.mail_dismissed", message_id=str(message_id), **acting(actor, read.department)
    )
    return read
