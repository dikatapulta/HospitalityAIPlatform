"""Порт платёжного провайдера (spec 0112 §2, ADR-037, ADR-007, FOUNDATION §8).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` здесь, адаптеры —
`integrations/payments/` (Fake обязателен), общий контрактный набор тестов
(`tests/test_payment_port.py`), адаптер в порт кладёт только composition root
(`set_payments`), выбор — `PAYMENT_BACKEND`. `None` в порте — онлайн-оплаты на контуре нет.

Деньги идут гостем напрямую на счёт отеля у провайдера (ADR-037 п. 1): порт не видит карт
и плательщика, только сумму, наши и чужие идентификаторы и ссылку. Наш id платежа —
ключ повтора у провайдера: повторное создание с тем же id даёт ту же ссылку (P-8).
Уведомление адаптер принимает телом как есть и сначала проверяет подпись (§8 правило 4).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

MAX_DESCRIPTION_LENGTH: Final = 200
MAX_PROVIDER_ID_LENGTH: Final = 128
MAX_URL_LENGTH: Final = 2048
CURRENCIES: Final = frozenset({"KZT"})


class ProviderPaymentStatus(enum.StrEnum):
    """Что знает провайдер о платеже."""

    PENDING = "pending"
    PAID = "paid"
    DECLINED = "declined"
    EXPIRED = "expired"
    # Ссылку сняли до оплаты по нашей просьбе (`cancel_payment`).
    CANCELLED = "cancelled"


class PaymentCapability(enum.StrEnum):
    """Что умеет не каждый провайдер (spec 0100 §6): без умения адаптер отвечает отказом."""

    # Снять неоплаченную ссылку раньше её срока.
    CANCEL = "cancel"


def _require_utc(value: datetime, *, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware UTC")


def _require_provider_id(value: str, *, name: str) -> None:
    if not value or len(value) > MAX_PROVIDER_ID_LENGTH:
        raise ValueError(f"{name} must be 1..{MAX_PROVIDER_ID_LENGTH} characters")


def _require_amount(value: int, *, name: str) -> None:
    if value <= 0:
        raise ValueError(f"{name} must be a positive amount in minor units")


@dataclass(frozen=True)
class PaymentCreate:
    """Что платить: `payment_id` — наш id и ключ повтора у провайдера."""

    payment_id: uuid.UUID
    amount_minor: int
    currency: str
    description: str
    return_url: str
    notification_url: str
    expires_at: datetime

    def __post_init__(self) -> None:
        _require_amount(self.amount_minor, name="amount_minor")
        if self.currency not in CURRENCIES:
            raise ValueError(f"unsupported currency: {self.currency!r}")
        if not self.description or len(self.description) > MAX_DESCRIPTION_LENGTH:
            raise ValueError(f"description must be 1..{MAX_DESCRIPTION_LENGTH} characters")
        for name, url in (
            ("return_url", self.return_url),
            ("notification_url", self.notification_url),
        ):
            if not url.startswith(("https://", "http://")) or len(url) > MAX_URL_LENGTH:
                raise ValueError(f"{name} must be an absolute http(s) URL")
        _require_utc(self.expires_at, name="expires_at")


@dataclass(frozen=True)
class PaymentLink:
    """Ответ на создание: куда отправить гостя и до какого времени ссылка жива."""

    provider_payment_id: str
    payment_url: str
    expires_at: datetime
    # Строка QR, если провайдер её даёт (Kaspi QR); Fake — None.
    qr_payload: str | None = None

    def __post_init__(self) -> None:
        _require_provider_id(self.provider_payment_id, name="provider_payment_id")
        if not self.payment_url.startswith(("https://", "http://")):
            raise ValueError("payment_url must be an absolute http(s) URL")
        _require_utc(self.expires_at, name="expires_at")


@dataclass(frozen=True)
class PaymentState:
    """Статус платежа у провайдера — для сверки (spec 0112 §4)."""

    provider_payment_id: str
    status: ProviderPaymentStatus
    amount_minor: int
    refunded_minor: int
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_provider_id(self.provider_payment_id, name="provider_payment_id")
        _require_utc(self.updated_at, name="updated_at")


@dataclass(frozen=True)
class RefundCreate:
    """Вернуть часть или всю сумму: `refund_id` — наш ключ повтора возврата."""

    provider_payment_id: str
    refund_id: uuid.UUID
    amount_minor: int

    def __post_init__(self) -> None:
        _require_provider_id(self.provider_payment_id, name="provider_payment_id")
        _require_amount(self.amount_minor, name="amount_minor")


@dataclass(frozen=True)
class RefundResult:
    provider_refund_id: str
    amount_minor: int


@dataclass(frozen=True)
class PaymentNotification:
    """Уведомление провайдера после проверки подписи.

    `event_id` — идентификатор события у провайдера: по нему повтор не записывается
    дважды. `payment_id` — наш id: уведомление, пришедшее раньше ответа на создание,
    находит платёж по нему, а не по `provider_payment_id`.
    """

    event_id: str
    payment_id: uuid.UUID
    provider_payment_id: str
    status: ProviderPaymentStatus
    amount_minor: int
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_provider_id(self.event_id, name="event_id")
        _require_provider_id(self.provider_payment_id, name="provider_payment_id")
        if self.status is ProviderPaymentStatus.PENDING:
            raise ValueError("a notification reports a final status, not pending")
        _require_utc(self.occurred_at, name="occurred_at")


class PaymentProviderUnavailableError(RuntimeError):
    """Провайдер не ответил или ответил ошибкой сервера — повтор позже безопасен."""


class PaymentNotFoundError(LookupError):
    """У провайдера нет платежа с таким идентификатором."""


class PaymentRejectedError(ValueError):
    """Провайдер отказал по существу: ключ повтора с другой суммой, возврат сверх оплаты."""


class NotificationSignatureError(ValueError):
    """Подпись уведомления нет или она не совпала — тело не разбирается."""


class PaymentPort(Protocol):
    """Платёжный провайдер отеля.

    Контракт (общие тесты — `tests/test_payment_port.py`):
    - `create_payment` с тем же `payment_id` и той же суммой — та же ссылка (P-8); с другой
      суммой — `PaymentRejectedError`;
    - `get_payment` неизвестного — `PaymentNotFoundError`; ссылка после `expires_at` без
      оплаты — `expired`;
    - `refund` неоплаченного или сверх оплаченного — `PaymentRejectedError`; повтор с тем же
      `refund_id` — тот же итог без второго возврата;
    - `cancel_payment` снимает неоплаченную ссылку: ответ — `cancelled`, повтор — тот же ответ;
      платёж уже закрыт (оплачен, отклонён, истёк) — его состояние без изменений: деньги,
      пришедшие раньше отзыва, не теряются. Адаптер без умения `CANCEL` —
      `PaymentRejectedError`;
    - `parse_notification` с чужой, пустой подписью или изменённым телом —
      `NotificationSignatureError`;
    - сбой связи в любом методе — `PaymentProviderUnavailableError`;
    - `check` — health адаптера (§8 правило 1).
    """

    backend: str
    capabilities: frozenset[PaymentCapability]

    async def create_payment(self, request: PaymentCreate) -> PaymentLink: ...

    async def get_payment(self, provider_payment_id: str) -> PaymentState: ...

    async def cancel_payment(self, provider_payment_id: str) -> PaymentState: ...

    async def refund(self, request: RefundCreate) -> RefundResult: ...

    def parse_notification(
        self, body: bytes, headers: Mapping[str, str]
    ) -> PaymentNotification: ...

    async def check(self) -> bool: ...


_payments: PaymentPort | None = None


def set_payments(payments: PaymentPort | None) -> None:
    """Положить адаптер процесса (или `None` — онлайн-оплаты нет). Зовёт composition root."""
    global _payments
    _payments = payments


def payments_or_none() -> PaymentPort | None:
    """Адаптер процесса; `None` — онлайн-оплаты на контуре нет (деградация, ADR-037 п. 7)."""
    return _payments
