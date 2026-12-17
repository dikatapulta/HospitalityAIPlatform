"""Обезличивание данных «Продаж» — общее для прохода сроков (`retention.py`) и «Стереть данные
человека» (`erasure.py`), spec 0108 §5.

Обезличить — убрать то, что называет человека, и оставить сделку: номер, вид, статус, даты,
число гостей и номеров, отметки, версии предложения с ценами и вехи оплаты остаются отчётам.
Все функции — в сессии и `tenant_context` вызывающего; повтор ничего не меняет (P-8).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from hospitality.modules.sales.client_models import (
    ClientKind,
    SalesClient,
    SalesClientRequisites,
    SalesContact,
)
from hospitality.modules.sales.models import SalesHandover, SalesInquiry
from hospitality.modules.sales.quote_models import SalesQuote, SalesQuoteLine

# Суть запроса — обязательное поле; после срока вместо неё эта строка (видна в карточке).
SCRUBBED_SUMMARY: Final = "Обезличено по сроку хранения"
# Имя частного заказчика после срока или стирания.
SCRUBBED_CLIENT_NAME: Final = "Частный заказчик (обезличен)"


async def rowcount(session: AsyncSession, statement: Executable) -> int:
    return cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0


async def scrub_inquiries(
    session: AsyncSession, inquiry_ids: Collection[uuid.UUID], now: datetime
) -> int:
    """Лента запроса: суть, контактное лицо, заметки преемнику, комментарии и основание ответа
    версий, названия и «что включено» строк сметы. Вернуть число обезличенных запросов."""
    if not inquiry_ids:
        return 0
    ids = list(inquiry_ids)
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
    """«Что помнить» — заметки о людях клиента, у клиента любого вида."""
    if not client_ids:
        return 0
    return await rowcount(
        session,
        update(SalesClient)
        .where(SalesClient.id.in_(list(client_ids)), SalesClient.remember_ciphertext.is_not(None))
        .values(remember_ciphertext=None, updated_at=SalesClient.updated_at),
    )


async def scrub_private_clients(
    session: AsyncSession, client_ids: Collection[uuid.UUID], now: datetime
) -> int:
    """Частный заказчик (он же плательщик-человек): имя, ИИН, «Что помнить», реквизиты и
    контакты. У компании и агентства не трогает ничего — их название и БИН не ПД."""
    if not client_ids:
        return 0
    ids = list(
        await session.scalars(
            select(SalesClient.id).where(
                SalesClient.id.in_(list(client_ids)), SalesClient.kind == ClientKind.PRIVATE
            )
        )
    )
    if not ids:
        return 0
    await session.execute(
        delete(SalesClientRequisites).where(SalesClientRequisites.client_id.in_(ids))
    )
    await session.execute(delete(SalesContact).where(SalesContact.client_id.in_(ids)))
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
