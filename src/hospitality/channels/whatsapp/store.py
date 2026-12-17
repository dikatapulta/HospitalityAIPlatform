"""Записи канала WhatsApp: номер и окно гостя, счётчик отправленных (spec 0102 §3.7, §4.4).

Каждая функция — своя транзакция внутри `tenant_context`, как `channels/common/store.py`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from hospitality.channels.whatsapp.models import WhatsAppContact, WhatsAppSentMessage
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import current_tenant_id


class Contact(NamedTuple):
    wa_id: str
    language: str | None
    last_inbound_at: datetime


class SentCounts(NamedTuple):
    """Строка счётчика: отправлено, платных по Meta, из них шаблонов."""

    sent: int
    billable: int
    billable_templates: int


async def remember_contact(
    conversation_id: uuid.UUID, wa_id: str, inbound_at: datetime, *, language: str | None = None
) -> str | None:
    """Номер и время сообщения гостя; окно только вперёд, язык — только новым значением.

    Зовут согласие (с языком кнопки) и каждое сохранённое входящее после него (§3.7).
    Возвращает язык гостя после записи.
    """
    now = utc_now()
    inserted = pg_insert(WhatsAppContact).values(
        conversation_id=conversation_id,
        tenant_id=current_tenant_id(),
        wa_id=wa_id,
        language=language,
        last_inbound_at=inbound_at,
        created_at=now,
        updated_at=now,
    )
    statement = inserted.on_conflict_do_update(
        index_elements=[WhatsAppContact.conversation_id],
        set_={
            "wa_id": inserted.excluded.wa_id,
            "language": func.coalesce(inserted.excluded.language, WhatsAppContact.language),
            "last_inbound_at": func.greatest(
                WhatsAppContact.last_inbound_at, inserted.excluded.last_inbound_at
            ),
            "updated_at": now,
        },
    ).returning(WhatsAppContact.language)
    async with session_scope() as session:
        stored: str | None = (await session.execute(statement)).scalar_one()
    return stored


async def load_contact(conversation_id: uuid.UUID) -> Contact | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                select(
                    WhatsAppContact.wa_id,
                    WhatsAppContact.language,
                    WhatsAppContact.last_inbound_at,
                ).where(WhatsAppContact.conversation_id == conversation_id)
            )
        ).one_or_none()
    return Contact(row.wa_id, row.language, row.last_inbound_at) if row is not None else None


async def record_sent(
    ref: str | None, message_type: str, *, template_name: str | None = None
) -> None:
    """Строка счётчика на каждое отправленное (§4.4); `ref` — `message_ref(wamid)`.

    Сам wamid сюда не попадает: он несёт номер гостя (`normalize.message_ref`). Без
    wamid считать нечего.
    """
    if not ref:
        return
    statement = (
        pg_insert(WhatsAppSentMessage)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            wamid=ref[:128],
            message_type=message_type,
            template_name=template_name,
            sent_at=utc_now(),
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "wamid"])
    )
    async with session_scope() as session:
        await session.execute(statement)


async def apply_status(
    ref: str, status: str, *, billable: bool | None, pricing_category: str | None
) -> bool:
    """Статус Meta к отправленному по `message_ref(wamid)`; False — не наше (или не записано)."""
    async with session_scope() as session:
        result = await session.execute(
            update(WhatsAppSentMessage)
            .where(WhatsAppSentMessage.wamid == ref[:128])
            .values(
                status=status[:16],
                billable=func.coalesce(billable, WhatsAppSentMessage.billable),
                pricing_category=func.coalesce(
                    pricing_category[:32] if pricing_category else None,
                    WhatsAppSentMessage.pricing_category,
                ),
            )
        )
    return bool(getattr(result, "rowcount", 0))


async def sent_counts_since(since: datetime) -> SentCounts:
    """Счётчик с момента `since` (начало месяца — у копии сводки)."""
    async with session_scope() as session:
        row = (
            await session.execute(
                select(
                    func.count(),
                    func.count().filter(WhatsAppSentMessage.billable.is_(True)),
                    func.count().filter(
                        WhatsAppSentMessage.billable.is_(True),
                        WhatsAppSentMessage.message_type == "template",
                    ),
                ).where(WhatsAppSentMessage.sent_at >= since)
            )
        ).one()
    return SentCounts(int(row[0]), int(row[1]), int(row[2]))
