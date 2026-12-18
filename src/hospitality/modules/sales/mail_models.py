"""ORM-модели переписки «Продаж» (spec 0098 §3, §7; spec 0100 §3; миграция 0120).

`sales_messages` — лента переписки: письма общего ящика отдела, входящие и исходящие. Строка
без запроса — «Входящие без запроса»; «Не запрос» — `dismissed_at`. Записи менеджера о звонке,
встрече и показе добавит в ту же таблицу Н-4 (#1602) новым значением `channel`.

Тема и текст — шифртекст (`platform/field_encryption`): письма о людях клиента. Адреса — открыто:
по ним цепочка находит запрос, контакт — клиента, а «Стереть данные человека» — письма
(spec 0108 §5). Ключ повтора входящего — `Message-ID` в ящике; у исходящего `Message-ID`
собран из id строки (`build_message_id`) — тот же ключ при повторе отправки (P-8).

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary`, RLS-блок — в миграции.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import enum_type
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.ports.mailbox import (
    MAX_ADDRESS_LENGTH,
    MAX_CURSOR_LENGTH,
    MAX_MESSAGE_ID_LENGTH,
)
from hospitality.shared.tenancy import current_tenant_id

MESSAGES_TABLE: Final = "sales_messages"


class MessageChannel(enum.StrEnum):
    """Канал строки ленты; Н-4 добавит записи менеджера (звонок, встреча, показ)."""

    MAIL = "mail"


class MessageDirection(enum.StrEnum):
    IN = "in"
    OUT = "out"


class DeliveryState(enum.StrEnum):
    """Исход исходящего письма (spec 0100 §3): ждёт воркера, ушло, сервер отказал, могло уйти."""

    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


class AttachmentState(enum.StrEnum):
    """Вложение в ленте: файл лежит; отклонён при приёме (тип, размер, вирус); удалён сроком."""

    STORED = "stored"
    REJECTED = "rejected"
    DELETED = "deleted"


class SalesMessage(Base):
    """Строка ленты переписки. `inquiry_id` NULL — «Входящие без запроса»; `delivery` есть
    ровно у исходящего. `attachments` — список `{"file_id", "name", "state"}`: имя файла
    бывает о человеке и уходит со сроком вместе с текстом."""

    __tablename__ = MESSAGES_TABLE
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "mailbox", "external_id", name="uq_sales_messages_external_id"
        ),
        CheckConstraint("(direction = 'out') = (delivery IS NOT NULL)", name="out_has_delivery"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    department: Mapped[SalesDepartment] = mapped_column(
        enum_type(SalesDepartment, "sales_department")
    )
    channel: Mapped[MessageChannel] = mapped_column(
        enum_type(MessageChannel, "sales_message_channel")
    )
    direction: Mapped[MessageDirection] = mapped_column(
        enum_type(MessageDirection, "sales_message_direction")
    )
    mailbox: Mapped[str] = mapped_column(String(MAX_ADDRESS_LENGTH))
    external_id: Mapped[str] = mapped_column(String(MAX_MESSAGE_ID_LENGTH))
    thread_ids: Mapped[list[str]] = mapped_column(
        ARRAY(String(MAX_MESSAGE_ID_LENGTH)), default=list, server_default=text("'{}'")
    )
    from_address: Mapped[str | None] = mapped_column(String(MAX_ADDRESS_LENGTH))
    to_addresses: Mapped[list[str]] = mapped_column(
        ARRAY(String(MAX_ADDRESS_LENGTH)), default=list, server_default=text("'{}'")
    )
    cc_addresses: Mapped[list[str]] = mapped_column(
        ARRAY(String(MAX_ADDRESS_LENGTH)), default=list, server_default=text("'{}'")
    )
    subject_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    body_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(), default=list, server_default=text("'[]'::jsonb")
    )
    # Входящее — когда пришло; исходящее — когда менеджер нажал «Отправить».
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime())
    delivery: Mapped[DeliveryState | None] = mapped_column(
        enum_type(DeliveryState, "sales_message_delivery")
    )
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # «Оно ушло» у письма с исходом `unknown` — кто подтвердил.
    delivery_confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    dismissed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    dismissed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    anonymized_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class SalesMessageMove(Base):
    """«Перенесено» (spec 0098 §7): письмо ушло из запроса или «Входящих без запроса» (NULL)
    в другой запрос или обратно. Строка видна в лентах обоих запросов; разбор письма программой
    при приёме строки не пишет — строка всегда действие человека."""

    __tablename__ = "sales_message_moves"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{MESSAGES_TABLE}.id", ondelete="CASCADE"), index=True
    )
    from_inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    to_inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class SalesMailboxState(Base):
    """Чтение ящика отдела: курсор адаптера и последняя удачная синхронизация (spec 0100 §3).
    `silence_alerted_at` — эпизод молчания уже назван команде; удачная синхронизация его
    закрывает (NULL)."""

    __tablename__ = "sales_mailbox_state"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    mailbox: Mapped[str] = mapped_column(String(MAX_ADDRESS_LENGTH), primary_key=True)
    cursor: Mapped[str | None] = mapped_column(String(MAX_CURSOR_LENGTH))
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    silence_alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Первая попытка чтения: от неё считается молчание ящика, который ни разу не прочитали.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
