"""Схемы модуля payments на границе (spec 0112, P-7)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from hospitality.modules.payments.models import PaymentPurpose
from hospitality.shared.ports.payments import CURRENCIES, MAX_DESCRIPTION_LENGTH, MAX_URL_LENGTH


class PaymentStatus(enum.StrEnum):
    """Состояние платежа, посчитанное из событий журнала (spec 0112 §4)."""

    PENDING = "pending"
    PAID = "paid"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    FAILED = "failed"


class PaymentStart(BaseModel):
    """Начать онлайн-оплату: сумму считает потребитель на сервере, не гость.

    `expires_at` — срок ссылки, если он не 30 минут, а задан потребителем (веха продаж — до
    конца дня её срока). `actor_user_id` — сотрудник, который выпустил ссылку; None — гость.
    """

    model_config = ConfigDict(frozen=True)

    purpose: PaymentPurpose
    reference_id: uuid.UUID
    amount_minor: int = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)
    description: str = Field(min_length=1, max_length=MAX_DESCRIPTION_LENGTH)
    return_url: str = Field(min_length=8, max_length=MAX_URL_LENGTH)
    expires_at: AwareDatetime | None = None
    actor_user_id: uuid.UUID | None = None

    def model_post_init(self, _context: object) -> None:
        if self.currency not in CURRENCIES:
            raise ValueError(f"unsupported currency: {self.currency!r}")


class PaymentLinkRead(BaseModel):
    """Куда отправить гостя."""

    payment_id: uuid.UUID
    payment_url: str
    expires_at: datetime
    reused: bool


class RefundAttempt(BaseModel):
    """Возврат в журнале: `done` — провайдер вернул; иначе просили, а ответа «вернул» нет."""

    refund_id: uuid.UUID
    amount_minor: int
    done: bool
    requested_at: datetime


class PaymentRead(BaseModel):
    """Платёж с состоянием из журнала."""

    id: uuid.UUID
    purpose: PaymentPurpose
    reference_id: uuid.UUID
    amount_minor: int
    currency: str
    status: PaymentStatus
    paid_minor: int
    refunded_minor: int
    provider_payment_id: str | None
    created_at: datetime
    # Когда записана оплата: из двух оплат одного заказа применена та, что записана первой.
    paid_at: datetime | None = None
    # Ссылка и её срок — из события выпуска; у платежа без ссылки (`failed`) их нет.
    payment_url: str | None = None
    expires_at: datetime | None = None
    # Когда записан отказ, срок, отзыв или сбой создания — у платежа, который не оплатят.
    closed_at: datetime | None = None
    # Последняя неудачная попытка отозвать ссылку: по ней ещё можно заплатить.
    cancel_failed_at: datetime | None = None
    refunds: tuple[RefundAttempt, ...] = ()

    def is_open(self, now: datetime) -> bool:
        """По ссылке ещё можно заплатить: выпущена, не закрыта, срок не вышел."""
        return (
            self.status is PaymentStatus.PENDING
            and self.expires_at is not None
            and self.expires_at > now
        )


class RefundRead(BaseModel):
    """Итог возврата."""

    payment_id: uuid.UUID
    refund_id: uuid.UUID
    amount_minor: int
    refunded_minor: int
