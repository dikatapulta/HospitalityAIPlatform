"""Обезличивание данных «Продаж» — общее для прохода сроков (`retention.py`) и «Стереть данные
человека» (`erasure.py`), spec 0108 §5.

Обезличить — убрать то, что называет человека, и оставить сделку: номер, вид, статус, даты,
число гостей и номеров, отметки, версии предложения с ценами, вехи оплаты и суммы поступлений
остаются отчётам; у задач — правило, срок и исполнитель. Все функции — в сессии и
`tenant_context` вызывающего; повтор ничего не меняет (P-8).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, Select, and_, case, delete, func, null, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from hospitality.modules.sales.client_models import (
    ClientKind,
    SalesClient,
    SalesClientRequisites,
    SalesContact,
)
from hospitality.modules.sales.group_retention import scrub_sheet_texts
from hospitality.modules.sales.mail_scrub import messages_of_inquiries, scrub_messages
from hospitality.modules.sales.models import SalesHandover, SalesInquiry, SalesPayment
from hospitality.modules.sales.money_models import (
    ReceiptSource,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.notes import scrub_notes
from hospitality.modules.sales.quote_models import SalesQuote, SalesQuoteLine
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.timeline_models import SalesNote

# Суть запроса — обязательное поле; после срока вместо неё эта строка (видна в карточке).
SCRUBBED_SUMMARY: Final = "Обезличено по сроку хранения"
# Имя частного заказчика после срока или стирания.
SCRUBBED_CLIENT_NAME: Final = "Частный заказчик (обезличен)"
# Причина «Не наша оплата» и «Продолжить без полной оплаты» обязательна (CHECK) — вместо неё.
SCRUBBED_REASON: Final = SCRUBBED_SUMMARY
# Пятый разряд БИН не бывает 0–3 (правила формирования ИИН и БИН), у ИИН это первая цифра дня
# рождения — 0–3. Компания и ИП(С) платят с БИН: их название и номер — не ПД.
_IIN_FIFTH_DIGITS: Final = ("0", "1", "2", "3")


def inquiry_closed_at() -> ColumnElement[datetime]:
    """Когда запрос закрыт: `closed_at`, у строк до него — последняя правка."""
    return func.coalesce(SalesInquiry.closed_at, SalesInquiry.updated_at)


async def rowcount(session: AsyncSession, statement: Executable) -> int:
    return cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0


def payer_is_person() -> ColumnElement[bool]:
    """Плательщик поступления — человек: ИИН, а без номера — неизвестно кто, и тогда тоже он."""
    return or_(
        SalesReceipt.payer_bin_iin.is_(None),
        func.substr(SalesReceipt.payer_bin_iin, 5, 1).in_(_IIN_FIFTH_DIGITS),
    )


def _receipt_has_pd() -> ColumnElement[bool]:
    return or_(
        SalesReceipt.purpose.is_not(None),
        and_(SalesReceipt.source == ReceiptSource.MANUAL, SalesReceipt.external_id.is_not(None)),
        and_(
            SalesReceipt.foreign_reason.is_not(None),
            SalesReceipt.foreign_reason != SCRUBBED_REASON,
        ),
        and_(
            payer_is_person(),
            or_(SalesReceipt.payer_name.is_not(None), SalesReceipt.payer_bin_iin.is_not(None)),
        ),
    )


def receipts_of_inquiries(inquiry_ids: Collection[uuid.UUID]) -> Select[uuid.UUID]:
    """Поступления запросов: пришедшие по ним, отнесённые к их вехам и повторы тех и других."""
    ids = list(inquiry_ids)
    allocated = (
        select(SalesReceiptAllocation.receipt_id)
        .join(SalesPayment, SalesPayment.id == SalesReceiptAllocation.payment_id)
        .where(SalesPayment.inquiry_id.in_(ids))
    )
    own = select(SalesReceipt.id).where(
        or_(SalesReceipt.inquiry_id.in_(ids), SalesReceipt.id.in_(allocated))
    )
    return select(SalesReceipt.id).where(
        or_(SalesReceipt.id.in_(own), SalesReceipt.same_as_receipt_id.in_(own))
    )


async def scrub_receipts(
    session: AsyncSession, receipt_ids: Collection[uuid.UUID] | Select[uuid.UUID]
) -> int:
    """Поступления: назначение платежа, номер платёжки, внесённый рукой, причина «Не наша
    оплата»; плательщик — если он человек. Дата, сумма, состояние и распределения остаются.
    Номер документа 1С и id платежа провайдера — ключ повтора: без него тот же файл вернул бы
    поступление с именем заново. Вернуть число обезличенных поступлений."""
    if not isinstance(receipt_ids, Select):
        if not receipt_ids:
            return 0
        receipt_ids = list(receipt_ids)
    person = payer_is_person()
    return await rowcount(
        session,
        update(SalesReceipt)
        .where(SalesReceipt.id.in_(receipt_ids), _receipt_has_pd())
        .values(
            purpose=None,
            external_id=case(
                (SalesReceipt.source == ReceiptSource.MANUAL, null()),
                else_=SalesReceipt.external_id,
            ),
            foreign_reason=case(
                (SalesReceipt.foreign_reason.is_(None), null()), else_=SCRUBBED_REASON
            ),
            payer_name=case((person, null()), else_=SalesReceipt.payer_name),
            payer_bin_iin=case((person, null()), else_=SalesReceipt.payer_bin_iin),
        ),
    )


async def scrub_tasks(session: AsyncSession, *conditions: ColumnElement[bool]) -> int:
    """Текст ручных задач — слова сотрудника, бывают с именами (#1514): вместо него
    `SCRUBBED_SUMMARY`. У задач правил текста нет — их надпись из правила."""
    if not conditions:
        return 0
    return await rowcount(
        session,
        update(SalesTask)
        .where(
            SalesTask.rule == TaskRule.MANUAL,
            SalesTask.text != SCRUBBED_SUMMARY,
            or_(*conditions),
        )
        .values(text=SCRUBBED_SUMMARY),
    )


async def scrub_inquiries(
    session: AsyncSession, inquiry_ids: Collection[uuid.UUID], now: datetime
) -> int:
    """Лента запроса: суть, контактное лицо, письма (`mail_scrub.scrub_messages`), записи
    звонков, встреч и показов (`notes.scrub_notes`), заметки преемнику, комментарии и основание
    ответа версий, названия и «что включено» строк сметы, поступления запроса
    (`scrub_receipts`), причины «Продолжить без полной оплаты» его вех, текст листов для служб
    и текст его задач. Вернуть число обезличенных запросов."""
    if not inquiry_ids:
        return 0
    ids = list(inquiry_ids)
    await scrub_messages(session, messages_of_inquiries(ids), now)
    await scrub_receipts(session, receipts_of_inquiries(ids))
    await scrub_tasks(session, SalesTask.inquiry_id.in_(ids))
    await scrub_notes(session, SalesNote.inquiry_id.in_(ids))
    await scrub_sheet_texts(session, ids)
    await session.execute(
        update(SalesPayment)
        .where(
            SalesPayment.inquiry_id.in_(ids),
            SalesPayment.waive_reason.is_not(None),
            SalesPayment.waive_reason != SCRUBBED_REASON,
        )
        .values(waive_reason=SCRUBBED_REASON)
    )
    await session.execute(
        update(SalesHandover)
        .where(SalesHandover.inquiry_id.in_(ids), SalesHandover.note_ciphertext.is_not(None))
        .values(note_ciphertext=None)
    )
    quote_ids = select(SalesQuote.id).where(SalesQuote.inquiry_id.in_(ids))
    await session.execute(
        update(SalesQuoteLine)
        .where(
            SalesQuoteLine.quote_id.in_(quote_ids),
            or_(SalesQuoteLine.title.is_not(None), SalesQuoteLine.included.is_not(None)),
        )
        .values(title=None, included=None)
    )
    await session.execute(
        update(SalesQuote)
        .where(
            SalesQuote.inquiry_id.in_(ids),
            or_(
                SalesQuote.approval_comment.is_not(None),
                SalesQuote.return_comment.is_not(None),
                SalesQuote.answer_basis.is_not(None),
            ),
        )
        .values(approval_comment=None, return_comment=None, answer_basis=None)
    )
    # `updated_at` не трогаем: обезличивание — не правка менеджера.
    return await rowcount(
        session,
        update(SalesInquiry)
        .where(SalesInquiry.id.in_(ids))
        .values(
            summary=SCRUBBED_SUMMARY,
            contact_id=None,
            anonymized_at=now,
            updated_at=SalesInquiry.updated_at,
        ),
    )


async def delete_contacts(session: AsyncSession, contact_ids: Collection[uuid.UUID]) -> int:
    """Контактные лица — удалить целиком: запросы теряют ссылку (`SET NULL`)."""
    if not contact_ids:
        return 0
    return await rowcount(session, delete(SalesContact).where(SalesContact.id.in_(contact_ids)))


async def clear_remember(session: AsyncSession, client_ids: Collection[uuid.UUID]) -> int:
    """«Что помнить» и текст задач клиента — заметки о его людях, у клиента любого вида."""
    if not client_ids:
        return 0
    await scrub_tasks(session, SalesTask.client_id.in_(list(client_ids)))
    return await rowcount(
        session,
        update(SalesClient)
        .where(SalesClient.id.in_(list(client_ids)), SalesClient.remember_ciphertext.is_not(None))
        .values(remember_ciphertext=None, updated_at=SalesClient.updated_at),
    )


async def scrub_private_clients(
    session: AsyncSession, client_ids: Collection[uuid.UUID], now: datetime
) -> int:
    """Частный заказчик (он же плательщик-человек): имя, ИИН, «Что помнить», реквизиты,
    контакты, текст его задач и поступления с его ИИН — в любом запросе и без запроса. У
    компании и агентства не трогает ничего — их название и БИН не ПД."""
    if not client_ids:
        return 0
    rows = (
        await session.execute(
            select(SalesClient.id, SalesClient.bin_iin).where(
                SalesClient.id.in_(list(client_ids)), SalesClient.kind == ClientKind.PRIVATE
            )
        )
    ).all()
    if not rows:
        return 0
    ids = [row.id for row in rows]
    if iins := [row.bin_iin for row in rows if row.bin_iin is not None]:
        await scrub_receipts(
            session, select(SalesReceipt.id).where(SalesReceipt.payer_bin_iin.in_(iins))
        )
    await session.execute(
        delete(SalesClientRequisites).where(SalesClientRequisites.client_id.in_(ids))
    )
    await session.execute(delete(SalesContact).where(SalesContact.client_id.in_(ids)))
    await scrub_tasks(session, SalesTask.client_id.in_(ids))
    return await rowcount(
        session,
        update(SalesClient)
        .where(SalesClient.id.in_(ids))
        .values(
            name=SCRUBBED_CLIENT_NAME,
            bin_iin=None,
            remember_ciphertext=None,
            anonymized_at=now,
            updated_at=SalesClient.updated_at,
        ),
    )
