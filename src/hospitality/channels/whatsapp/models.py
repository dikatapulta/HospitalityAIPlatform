"""Таблицы канала WhatsApp (spec 0102 §5, миграция 0102). Обе тенантные — канон RLS 0002."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class WhatsAppContact(Base):
    """Номер гостя для отправки и его окно 24 часа (spec 0102 §3.3, §3.7).

    Единственное место номера телефона (`wa_id`, docs/PII_REGISTRY.md): пишется после
    согласия, живёт, пока жив диалог (`ON DELETE CASCADE` — ретеншн диалога уносит и его).
    `language` — язык, выбранный кнопкой согласия: им говорят непривязанному гостю
    и им выбирают язык шаблона. `last_inbound_at` — время последнего сообщения гостя
    по часам Meta, только вперёд.
    """

    __tablename__ = "whatsapp_contacts"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    wa_id: Mapped[str] = mapped_column(String(32))
    language: Mapped[str | None] = mapped_column(String(8))
    last_inbound_at: Mapped[datetime] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class WhatsAppSentMessage(Base):
    """Отправленное сообщение — строка счётчика расходов (spec 0102 §4.4). Без ПД.

    Ни номера, ни текста, ни диалога: строка нужна только для «отправлено N, платных M,
    из них шаблонов K» в копии утренней сводки. Колонка `wamid` хранит не сам wamid
    (в нём номер гостя), а `normalize.message_ref` — SHA-256 от него: по нему статус Meta
    находит строку. `billable` и `pricing_category` дописывает статус Meta; NULL — статус
    ещё не пришёл.
    """

    __tablename__ = "whatsapp_sent_messages"
    __table_args__ = (UniqueConstraint("tenant_id", "wamid"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    wamid: Mapped[str] = mapped_column(String(128))
    # text | buttons | template
    message_type: Mapped[str] = mapped_column(String(16))
    template_name: Mapped[str | None] = mapped_column(String(512))
    status: Mapped[str | None] = mapped_column(String(16))
    billable: Mapped[bool | None] = mapped_column(Boolean())
    pricing_category: Mapped[str | None] = mapped_column(String(32))
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)
