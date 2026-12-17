"""ORM-модели коммерческого предложения (spec 0106 §3): версия и её строки.

Версия — неизменяемый снимок условий: правится только `draft`, вне черновика строки и условия
не меняются никогда (`quotes.py`). Одна «живая» версия (черновик → отправлено) и одна
принятая на запрос — частичные уникальные индексы (миграция 0112): две вкладки не создадут
двух черновиков, двух принятых версий не бывает. RLS — канон 0002, как у соседних таблиц.
Деньги — `Numeric(12, 2)`, суммы строк и итог — целые (§6), не float.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import enum_type
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class QuoteStatus(enum.StrEnum):
    """Статус версии (§4); переходы — `quote_rules.py`."""

    DRAFT = "draft"
    PENDING = "pending"
    APPROVED = "approved"
    SENT = "sent"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"
    REPLACED = "replaced"


# «Живая» версия — та, что ещё может дойти до клиента; при появлении следующей она `replaced`.
LIVE_STATUSES: Final = frozenset(
    {QuoteStatus.DRAFT, QuoteStatus.PENDING, QuoteStatus.APPROVED, QuoteStatus.SENT}
)
_LIVE_SQL: Final = "status IN ('draft', 'pending', 'approved', 'sent')"


class QuoteLineKind(enum.StrEnum):
    """Строка снимка: номера (тип, номеров, даты, тариф) или строка сметы мероприятия."""

    ROOM = "room"
    EVENT = "event"


class EventLineKind(enum.StrEnum):
    """Вид строки сметы (spec 0099 §3): у сбора цена — процент от суммы строк."""

    RENT = "rent"
    PER_GUEST = "per_guest"
    ITEM = "item"
    SERVICE_CHARGE = "service_charge"


class SalesQuote(Base):
    """Версия коммерческого предложения запроса — «КП П-{n}/{v}».

    `needs_approval` вычисляется при «На утверждение» и «Отправить» (§4) и в черновике пуст.
    `approved_by_author` — автор утвердил своё, потому что второго утверждающего нет.
    `sent_message_id` — сообщение ленты, которым версия ушла клиенту (лента — Н-4, почта —
    #1516); пока его нет, отметка «Отправлено» — факт, что менеджер отправил сам.
    """

    __tablename__ = "sales_quotes"
    __table_args__ = (
        UniqueConstraint("inquiry_id", "version", name="uq_sales_quotes_version"),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint("total >= 0", name="total_not_negative"),
        CheckConstraint(
            "(status = 'replaced') = (replaced_by_version IS NOT NULL)",
            name="replaced_has_version",
        ),
        CheckConstraint(
            "status <> 'approved' OR approved_at IS NOT NULL", name="approved_has_time"
        ),
        CheckConstraint(
            "status NOT IN ('sent', 'accepted', 'declined') OR sent_at IS NOT NULL",
            name="sent_has_time",
        ),
        CheckConstraint(
            "status NOT IN ('accepted', 'declined') OR answer_basis IS NOT NULL",
            name="answer_has_basis",
        ),
        Index("uq_sales_quotes_live", "inquiry_id", unique=True, postgresql_where=_LIVE_SQL),
        Index(
            "uq_sales_quotes_accepted",
            "inquiry_id",
            unique=True,
            postgresql_where="status = 'accepted'",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer())
    status: Mapped[QuoteStatus] = mapped_column(
        enum_type(QuoteStatus, "sales_quote_status"), default=QuoteStatus.DRAFT
    )
    valid_until: Mapped[date] = mapped_column(Date())
    payment_terms: Mapped[str | None] = mapped_column(String(2000))
    cancellation_terms: Mapped[str | None] = mapped_column(String(2000))
    prices_include_vat: Mapped[bool] = mapped_column(Boolean())
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    needs_approval: Mapped[bool | None] = mapped_column(Boolean())
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    edited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Комментарии и основание ответа — слова сотрудника, бывают с именами: ПД (PII_REGISTRY).
    approval_comment: Mapped[str | None] = mapped_column(String(500))
    approved_by_author: Mapped[bool] = mapped_column(
        Boolean(), default=False, server_default=false()
    )
    returned_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    returned_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    return_comment: Mapped[str | None] = mapped_column(String(500))
    sent_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    sent_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    answered_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    answer_basis: Mapped[str | None] = mapped_column(String(255))
    replaced_by_version: Mapped[int | None] = mapped_column(Integer())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class SalesQuoteLine(Base):
    """Строка снимка (§3). Номера: тип, номеров, бесплатных, заезд и выезд, тариф за ночь,
    «что включено»; смета: вид, название, количество, цена (у сбора — процент). У обеих —
    скидка суммой и сумма строки (§6). Цена NULL — ещё не названа: только в черновике."""

    __tablename__ = "sales_quote_lines"
    __table_args__ = (
        UniqueConstraint("quote_id", "position", name="uq_sales_quote_lines_position"),
        CheckConstraint(
            "(kind = 'room') = (room_type IS NOT NULL AND rooms IS NOT NULL"
            " AND comp_rooms IS NOT NULL AND check_in IS NOT NULL AND check_out IS NOT NULL)",
            name="room_fields",
        ),
        CheckConstraint(
            "(kind = 'event') = (event_kind IS NOT NULL AND title IS NOT NULL"
            " AND quantity IS NOT NULL)",
            name="event_fields",
        ),
        CheckConstraint("check_out > check_in", name="check_out_after_check_in"),
        CheckConstraint("rooms > 0", name="rooms_positive"),
        CheckConstraint("comp_rooms >= 0 AND comp_rooms <= rooms", name="comp_rooms_range"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("price >= 0 AND discount >= 0 AND amount >= 0", name="money_not_negative"),
        CheckConstraint(
            "event_kind IS DISTINCT FROM 'service_charge' OR (price <= 100 AND discount = 0)",
            name="service_charge_percent",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    quote_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_quotes.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(SmallInteger())
    kind: Mapped[QuoteLineKind] = mapped_column(enum_type(QuoteLineKind, "sales_quote_line_kind"))
    room_type: Mapped[str | None] = mapped_column(String(63))
    rooms: Mapped[int | None] = mapped_column(Integer())
    comp_rooms: Mapped[int | None] = mapped_column(Integer())
    check_in: Mapped[date | None] = mapped_column(Date())
    check_out: Mapped[date | None] = mapped_column(Date())
    included: Mapped[str | None] = mapped_column(String(255))
    event_kind: Mapped[EventLineKind | None] = mapped_column(
        enum_type(EventLineKind, "sales_event_line_kind")
    )
    title: Mapped[str | None] = mapped_column(String(120))
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0.00"))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
