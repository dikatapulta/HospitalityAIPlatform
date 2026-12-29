"""ORM-модели модуля payments: платёж и его события (spec 0112 §3, ADR-037 п. 5).

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0138 (копия канона 0002). Обе — только вставка: право UPDATE у роли
приложения отозвано той же миграцией (план, Phase 3: «неизменяемость финансовых записей»),
как у ведомостей `billing`. Состояние платежа не хранится — оно считается из событий
(`service.payment_status`); исправление — новое событие. Деньги — целые `*_minor` (тиын).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Enum,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.ports.payments import MAX_PROVIDER_ID_LENGTH, MAX_URL_LENGTH
from hospitality.shared.tenancy import current_tenant_id


class PaymentPurpose(enum.StrEnum):
    """За что платёж: `reference_id` — id сущности этого вида."""

    ROOM_SERVICE_ORDER = "room_service_order"
    # Веха оплаты запроса отдела продаж (spec 0100 §6).
    SALES_PAYMENT = "sales_payment"


class PaymentEventKind(enum.StrEnum):
    """Что случилось с платежом (spec 0112 §3)."""

    LINK_ISSUED = "link_issued"
    CREATE_FAILED = "create_failed"
    PAID = "paid"
    DECLINED = "declined"
    EXPIRED = "expired"
    # Ссылку отозвали у провайдера; `cancel_failed` — просили, а он не отозвал.
    CANCELLED = "cancelled"
    CANCEL_FAILED = "cancel_failed"
    REFUND_REQUESTED = "refund_requested"
    REFUNDED = "refunded"
    REFUND_FAILED = "refund_failed"


class PaymentEventSource(enum.StrEnum):
    """Откуда мы узнали о событии."""

    PLATFORM = "platform"
    PROVIDER_NOTIFICATION = "provider_notification"
    PROVIDER_STATUS = "provider_status"
    STAFF = "staff"


def _varchar_enum[EnumT: enum.StrEnum](enum_class: type[EnumT], name: str, length: int) -> Enum:
    # Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=length,
        values_callable=lambda members: [member.value for member in members],
    )


purpose_column_type = _varchar_enum(PaymentPurpose, "payment_purpose", 32)
event_kind_column_type = _varchar_enum(PaymentEventKind, "payment_event_kind", 24)
event_source_column_type = _varchar_enum(PaymentEventSource, "payment_event_source", 24)


class Payment(Base):
    """Платёж: что, за что и сколько. Не правится; наш `id` — ключ повтора у провайдера."""

    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        Index("ix_payments_tenant_id_purpose_reference_id", "tenant_id", "purpose", "reference_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    purpose: Mapped[PaymentPurpose] = mapped_column(purpose_column_type)
    reference_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    amount_minor: Mapped[int] = mapped_column(BigInteger())
    currency: Mapped[str] = mapped_column(String(3))
    backend: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class PaymentEvent(Base):
    """Событие платежа — строка журнала, только вставка."""

    __tablename__ = "payment_events"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "provider_event_id", name="uq_payment_events_tenant_id_provider_event_id"
        ),
        # Один выпуск ссылки и одна оплата на платёж, один итог на возврат: повтор
        # уведомления или гонка двух «Оплатить» второй строки не добавят.
        Index(
            "uq_payment_events_link_issued",
            "payment_id",
            unique=True,
            postgresql_where=text("kind = 'link_issued'"),
        ),
        Index(
            "uq_payment_events_paid",
            "payment_id",
            unique=True,
            postgresql_where=text("kind = 'paid'"),
        ),
        Index(
            "uq_payment_events_refund_done",
            "refund_id",
            unique=True,
            postgresql_where=text("kind = 'refunded'"),
        ),
        CheckConstraint("amount_minor IS NULL OR amount_minor > 0", name="amount_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[PaymentEventKind] = mapped_column(event_kind_column_type)
    source: Mapped[PaymentEventSource] = mapped_column(event_source_column_type)
    provider_payment_id: Mapped[str | None] = mapped_column(String(MAX_PROVIDER_ID_LENGTH))
    provider_event_id: Mapped[str | None] = mapped_column(String(MAX_PROVIDER_ID_LENGTH + 16))
    amount_minor: Mapped[int | None] = mapped_column(BigInteger())
    payment_url: Mapped[str | None] = mapped_column(String(MAX_URL_LENGTH))
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    refund_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Кто вернул деньги (confirm-staff), выпустил или отозвал ссылку. Без SET NULL: строка не
    # правится, а учётки не удаляются — стёртая остаётся строкой `users` (ADR-008 §1).
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # Почему не вышло — текст исключения провайдера без данных гостя (их у порта нет).
    detail: Mapped[str | None] = mapped_column(Text())
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
