"""Fake-адаптер платёжного провайдера (ADR-007, spec 0112 §2).

Полноценный провайдер в памяти процесса: платёж с ключом повтора, ссылка со сроком,
оплата и отказ, возвраты частью и целиком, уведомления с подписью HMAC-SHA256 тела.
Сценарии, которые у настоящего провайдера делает гость на его странице, здесь — методы
`pay`, `decline`, `expire`: каждый возвращает подписанное уведомление (`SignedNotification`),
которое тест или страница staging (`fake_page.py`) доставляет на вебхук. `unavailable` —
провайдер «лёг»: каждый метод порта отвечает `PaymentProviderUnavailableError`. Отзыв ссылки
Fake умеет; `capabilities=frozenset()` — провайдер, который не умеет.

Состояние — память процесса: на staging один процесс uvicorn, воркер этих платежей не видит
(сверка там получает «не найден» и ждёт уведомления).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from hospitality.shared.db import utc_now
from hospitality.shared.ports.payments import (
    NotificationSignatureError,
    PaymentCapability,
    PaymentCreate,
    PaymentLink,
    PaymentNotFoundError,
    PaymentNotification,
    PaymentProviderUnavailableError,
    PaymentRejectedError,
    PaymentState,
    ProviderPaymentStatus,
    RefundCreate,
    RefundResult,
)

SIGNATURE_HEADER = "x-fake-signature"
FAKE_PAGE_PREFIX = "/payments/fake"


@dataclass(frozen=True)
class SignedNotification:
    """Уведомление, как его прислал бы провайдер: тело и заголовки."""

    body: bytes
    headers: dict[str, str]


@dataclass
class FakePayment:
    """Платёж у провайдера — то, что показывает страница Fake."""

    provider_payment_id: str
    request: PaymentCreate
    status: ProviderPaymentStatus = ProviderPaymentStatus.PENDING
    refunded_minor: int = 0
    updated_at: datetime = field(default_factory=utc_now)


class FakePaymentAdapter:
    """Провайдер в памяти; `base_url` — адрес контура, на нём живёт страница Fake."""

    backend = "fake"

    def __init__(
        self,
        *,
        base_url: str = "http://testserver",
        secret: bytes | None = None,
        clock: Callable[[], datetime] = utc_now,
        capabilities: frozenset[PaymentCapability] = frozenset(PaymentCapability),
    ) -> None:
        self.capabilities = capabilities
        self._base_url = base_url.rstrip("/")
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        self._clock = clock
        self._payments: dict[str, FakePayment] = {}
        self._by_payment_id: dict[uuid.UUID, str] = {}
        self._refunds: dict[uuid.UUID, RefundResult] = {}
        self.unavailable = False
        self.create_calls = 0

    # --- порт ---------------------------------------------------------------

    async def create_payment(self, request: PaymentCreate) -> PaymentLink:
        self._ensure_available()
        self.create_calls += 1
        provider_id = self._by_payment_id.get(request.payment_id)
        if provider_id is not None:
            existing = self._payments[provider_id]
            if existing.request.amount_minor != request.amount_minor:
                raise PaymentRejectedError("idempotency key reused with a different amount")
            return self._link(existing)
        provider_id = f"fake-{uuid.uuid4().hex}"
        payment = FakePayment(provider_payment_id=provider_id, request=request)
        self._payments[provider_id] = payment
        self._by_payment_id[request.payment_id] = provider_id
        return self._link(payment)

    async def get_payment(self, provider_payment_id: str) -> PaymentState:
        self._ensure_available()
        return self._state(self._find(provider_payment_id))

    async def cancel_payment(self, provider_payment_id: str) -> PaymentState:
        self._ensure_available()
        if PaymentCapability.CANCEL not in self.capabilities:
            raise PaymentRejectedError("this provider cannot cancel a payment link")
        payment = self._find(provider_payment_id)
        if payment.status is ProviderPaymentStatus.PENDING:
            payment.status = ProviderPaymentStatus.CANCELLED
            payment.updated_at = self._clock()
        return self._state(payment)

    @staticmethod
    def _state(payment: FakePayment) -> PaymentState:
        return PaymentState(
            provider_payment_id=payment.provider_payment_id,
            status=payment.status,
            amount_minor=payment.request.amount_minor,
            refunded_minor=payment.refunded_minor,
            updated_at=payment.updated_at,
        )

    async def refund(self, request: RefundCreate) -> RefundResult:
        self._ensure_available()
        done = self._refunds.get(request.refund_id)
        if done is not None:
            return done
        payment = self._find(request.provider_payment_id)
        if payment.status is not ProviderPaymentStatus.PAID:
            raise PaymentRejectedError("only a paid payment can be refunded")
        if payment.refunded_minor + request.amount_minor > payment.request.amount_minor:
            raise PaymentRejectedError("refund exceeds the paid amount")
        payment.refunded_minor += request.amount_minor
        payment.updated_at = self._clock()
        result = RefundResult(
            provider_refund_id=f"fake-refund-{uuid.uuid4().hex}", amount_minor=request.amount_minor
        )
        self._refunds[request.refund_id] = result
        return result

    def parse_notification(self, body: bytes, headers: Mapping[str, str]) -> PaymentNotification:
        signature = {key.lower(): value for key, value in headers.items()}.get(SIGNATURE_HEADER, "")
        if not signature or not hmac.compare_digest(signature, self._sign(body)):
            raise NotificationSignatureError("fake payment notification signature mismatch")
        try:
            data = json.loads(body)
            return PaymentNotification(
                event_id=str(data["event_id"]),
                payment_id=uuid.UUID(str(data["payment_id"])),
                provider_payment_id=str(data["provider_payment_id"]),
                status=ProviderPaymentStatus(data["status"]),
                amount_minor=int(data["amount_minor"]),
                occurred_at=datetime.fromisoformat(str(data["occurred_at"])),
            )
        except (KeyError, TypeError, ValueError) as error:
            # Подписано нашим ключом, но не разобралось — ошибка самого Fake, не гостя.
            raise NotificationSignatureError("fake payment notification is malformed") from error

    async def check(self) -> bool:
        return not self.unavailable

    # --- то, что у настоящего провайдера делает гость ------------------------

    def pay(self, provider_payment_id: str) -> SignedNotification:
        """Гость оплатил на странице провайдера."""
        payment = self._pending(provider_payment_id)
        payment.status = ProviderPaymentStatus.PAID
        payment.updated_at = self._clock()
        return self._notify(payment)

    def decline(self, provider_payment_id: str) -> SignedNotification:
        """Банк отказал или гость отказался на странице провайдера."""
        payment = self._pending(provider_payment_id)
        payment.status = ProviderPaymentStatus.DECLINED
        payment.updated_at = self._clock()
        return self._notify(payment)

    def expire(self, provider_payment_id: str) -> SignedNotification:
        """Срок ссылки вышел без оплаты — провайдер сообщает об этом."""
        payment = self._find(provider_payment_id)
        if payment.status is ProviderPaymentStatus.PENDING:
            payment.status = ProviderPaymentStatus.EXPIRED
            payment.updated_at = self._clock()
        return self._notify(payment)

    def payment(self, provider_payment_id: str) -> FakePayment:
        """Платёж для страницы Fake; нет — `PaymentNotFoundError`."""
        return self._find(provider_payment_id)

    def provider_id_for(self, payment_id: uuid.UUID) -> str | None:
        """Идентификатор провайдера по нашему id — тесты «уведомление раньше ответа»."""
        return self._by_payment_id.get(payment_id)

    # --- внутреннее ---------------------------------------------------------

    def _ensure_available(self) -> None:
        if self.unavailable:
            raise PaymentProviderUnavailableError("fake payment provider is unavailable")

    def _find(self, provider_payment_id: str) -> FakePayment:
        payment = self._payments.get(provider_payment_id)
        if payment is None:
            raise PaymentNotFoundError(provider_payment_id)
        if (
            payment.status is ProviderPaymentStatus.PENDING
            and self._clock() >= payment.request.expires_at
        ):
            payment.status = ProviderPaymentStatus.EXPIRED
            payment.updated_at = payment.request.expires_at
        return payment

    def _pending(self, provider_payment_id: str) -> FakePayment:
        payment = self._find(provider_payment_id)
        if payment.status is not ProviderPaymentStatus.PENDING:
            raise PaymentRejectedError(f"payment is {payment.status.value}, not pending")
        return payment

    def _link(self, payment: FakePayment) -> PaymentLink:
        return PaymentLink(
            provider_payment_id=payment.provider_payment_id,
            payment_url=f"{self._base_url}{FAKE_PAGE_PREFIX}/{payment.provider_payment_id}",
            expires_at=payment.request.expires_at,
        )

    def _notify(self, payment: FakePayment) -> SignedNotification:
        body = json.dumps(
            {
                "event_id": f"fake-event-{uuid.uuid4().hex}",
                "payment_id": str(payment.request.payment_id),
                "provider_payment_id": payment.provider_payment_id,
                "status": payment.status.value,
                "amount_minor": payment.request.amount_minor,
                "occurred_at": payment.updated_at.isoformat(),
            }
        ).encode()
        return SignedNotification(body=body, headers={SIGNATURE_HEADER: self._sign(body)})

    def _sign(self, body: bytes) -> str:
        return hmac.new(self._secret, body, hashlib.sha256).hexdigest()
