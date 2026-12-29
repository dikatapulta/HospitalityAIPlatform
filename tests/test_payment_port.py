"""Контрактные тесты порта платёжного провайдера (R-7, ADR-007, spec 0112 §8).

Канон `tests/test_file_storage_port.py`: один набор на все адаптеры порта параметризацией
фикстуры. То, что у настоящего провайдера делает гость на его странице (оплатить, отказаться),
и часы — у «пульта» адаптера (`Driver`): у Fake — его методы, у адаптера Kaspi будет песочница
провайдера. Новый адаптер — строка в `DRIVERS`; не прошёл набор — дефект адаптера.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

import pytest

from hospitality.integrations.payments import FakePaymentAdapter, SignedNotification
from hospitality.shared.db import utc_now
from hospitality.shared.ports.payments import (
    NotificationSignatureError,
    PaymentCapability,
    PaymentCreate,
    PaymentNotFoundError,
    PaymentPort,
    PaymentProviderUnavailableError,
    PaymentRejectedError,
    ProviderPaymentStatus,
    RefundCreate,
)


class FakeDriver:
    """Пульт Fake: часы, «гость оплатил / отказался», «провайдер лёг»."""

    def __init__(self) -> None:
        self.now = utc_now()
        self.adapter = FakePaymentAdapter(clock=lambda: self.now)
        self.port: PaymentPort = self.adapter

    def pay(self, provider_payment_id: str) -> SignedNotification:
        return self.adapter.pay(provider_payment_id)

    def decline(self, provider_payment_id: str) -> SignedNotification:
        return self.adapter.decline(provider_payment_id)

    def advance(self, delta: timedelta) -> None:
        self.now += delta

    def set_unavailable(self, unavailable: bool) -> None:
        self.adapter.unavailable = unavailable


DRIVERS: dict[str, Callable[[], FakeDriver]] = {"fake": FakeDriver}


@pytest.fixture(params=sorted(DRIVERS))
def driver(request: pytest.FixtureRequest) -> FakeDriver:
    return DRIVERS[request.param]()


def _request(
    *, amount: int = 572_000, payment_id: uuid.UUID | None = None, ttl: timedelta | None = None
) -> PaymentCreate:
    return PaymentCreate(
        payment_id=payment_id or uuid.uuid4(),
        amount_minor=amount,
        currency="KZT",
        description="Заказ в номер #12",
        return_url="https://staging.example/g/demo/512/menu#order=1",
        notification_url="https://staging.example/payments/notifications/demo",
        expires_at=utc_now() + (ttl or timedelta(minutes=30)),
    )


async def test_create_with_same_key_returns_same_link(driver: FakeDriver) -> None:
    request = _request()
    first = await driver.port.create_payment(request)
    again = await driver.port.create_payment(request)
    assert again == first
    assert first.payment_url.startswith(("https://", "http://"))


async def test_same_key_with_other_amount_is_rejected(driver: FakeDriver) -> None:
    request = _request()
    await driver.port.create_payment(request)
    with pytest.raises(PaymentRejectedError):
        await driver.port.create_payment(_request(payment_id=request.payment_id, amount=100))


async def test_status_follows_payment(driver: FakeDriver) -> None:
    link = await driver.port.create_payment(_request())
    assert (await driver.port.get_payment(link.provider_payment_id)).status is (
        ProviderPaymentStatus.PENDING
    )
    driver.pay(link.provider_payment_id)
    state = await driver.port.get_payment(link.provider_payment_id)
    assert state.status is ProviderPaymentStatus.PAID
    assert state.amount_minor == 572_000
    assert state.refunded_minor == 0


async def test_unknown_payment_is_not_found(driver: FakeDriver) -> None:
    with pytest.raises(PaymentNotFoundError):
        await driver.port.get_payment("no-such-payment")


async def test_link_expires_without_payment(driver: FakeDriver) -> None:
    link = await driver.port.create_payment(_request(ttl=timedelta(minutes=5)))
    driver.advance(timedelta(minutes=6))
    state = await driver.port.get_payment(link.provider_payment_id)
    assert state.status is ProviderPaymentStatus.EXPIRED
    with pytest.raises(PaymentRejectedError):
        driver.pay(link.provider_payment_id)


@pytest.mark.parametrize("outcome", ["pay", "decline"])
async def test_notification_round_trip(driver: FakeDriver, outcome: str) -> None:
    request = _request()
    link = await driver.port.create_payment(request)
    signed = (
        driver.pay(link.provider_payment_id)
        if outcome == "pay"
        else driver.decline(link.provider_payment_id)
    )
    notification = driver.port.parse_notification(signed.body, signed.headers)
    assert notification.payment_id == request.payment_id
    assert notification.provider_payment_id == link.provider_payment_id
    assert notification.amount_minor == request.amount_minor
    assert notification.status is (
        ProviderPaymentStatus.PAID if outcome == "pay" else ProviderPaymentStatus.DECLINED
    )
    assert isinstance(notification.occurred_at, datetime)
    assert notification.occurred_at.utcoffset() is not None


async def test_notification_signature_is_checked(driver: FakeDriver) -> None:
    link = await driver.port.create_payment(_request())
    signed = driver.pay(link.provider_payment_id)
    data = json.loads(signed.body)
    data["amount_minor"] = 1
    tampered = json.dumps(data).encode()
    for body, headers in (
        (tampered, signed.headers),
        (signed.body, {}),
        (signed.body, {name: "0" * 64 for name in signed.headers}),
    ):
        with pytest.raises(NotificationSignatureError):
            driver.port.parse_notification(body, headers)


async def test_other_adapter_secret_does_not_verify(driver: FakeDriver) -> None:
    other = FakeDriver()
    link = await other.port.create_payment(_request())
    signed = other.pay(link.provider_payment_id)
    with pytest.raises(NotificationSignatureError):
        driver.port.parse_notification(signed.body, signed.headers)


async def test_cancelled_link_cannot_be_paid(driver: FakeDriver) -> None:
    if PaymentCapability.CANCEL not in driver.port.capabilities:
        pytest.skip("провайдер не умеет отзывать ссылку")
    link = await driver.port.create_payment(_request())
    state = await driver.port.cancel_payment(link.provider_payment_id)
    assert state.status is ProviderPaymentStatus.CANCELLED
    assert await driver.port.cancel_payment(link.provider_payment_id) == state  # повтор
    assert (await driver.port.get_payment(link.provider_payment_id)) == state
    with pytest.raises(PaymentRejectedError):
        driver.pay(link.provider_payment_id)


async def test_cancel_after_payment_reports_paid(driver: FakeDriver) -> None:
    """Деньги пришли раньше отзыва: провайдер отвечает «оплачен», а не «отозван»."""
    if PaymentCapability.CANCEL not in driver.port.capabilities:
        pytest.skip("провайдер не умеет отзывать ссылку")
    link = await driver.port.create_payment(_request())
    driver.pay(link.provider_payment_id)
    state = await driver.port.cancel_payment(link.provider_payment_id)
    assert state.status is ProviderPaymentStatus.PAID


async def test_cancel_unknown_is_not_found(driver: FakeDriver) -> None:
    with pytest.raises(PaymentNotFoundError):
        await driver.port.cancel_payment("no-such-payment")


async def test_provider_without_cancel_refuses() -> None:
    adapter = FakePaymentAdapter(capabilities=frozenset())
    link = await adapter.create_payment(_request())
    with pytest.raises(PaymentRejectedError):
        await adapter.cancel_payment(link.provider_payment_id)
    assert (await adapter.get_payment(link.provider_payment_id)).status is (
        ProviderPaymentStatus.PENDING
    )


async def test_refund_part_then_rest_then_over(driver: FakeDriver) -> None:
    link = await driver.port.create_payment(_request(amount=10_000))
    driver.pay(link.provider_payment_id)
    part = RefundCreate(
        provider_payment_id=link.provider_payment_id, refund_id=uuid.uuid4(), amount_minor=4_000
    )
    first = await driver.port.refund(part)
    assert await driver.port.refund(part) == first  # повтор ключа — тот же итог
    await driver.port.refund(
        RefundCreate(
            provider_payment_id=link.provider_payment_id,
            refund_id=uuid.uuid4(),
            amount_minor=6_000,
        )
    )
    assert (await driver.port.get_payment(link.provider_payment_id)).refunded_minor == 10_000
    with pytest.raises(PaymentRejectedError):
        await driver.port.refund(
            RefundCreate(
                provider_payment_id=link.provider_payment_id,
                refund_id=uuid.uuid4(),
                amount_minor=1,
            )
        )


async def test_refund_of_unpaid_is_rejected(driver: FakeDriver) -> None:
    link = await driver.port.create_payment(_request())
    with pytest.raises(PaymentRejectedError):
        await driver.port.refund(
            RefundCreate(
                provider_payment_id=link.provider_payment_id,
                refund_id=uuid.uuid4(),
                amount_minor=100,
            )
        )


async def test_unavailable_provider_raises_and_reports_unhealthy(driver: FakeDriver) -> None:
    assert await driver.port.check() is True
    driver.set_unavailable(True)
    assert await driver.port.check() is False
    with pytest.raises(PaymentProviderUnavailableError):
        await driver.port.create_payment(_request())
    with pytest.raises(PaymentProviderUnavailableError):
        await driver.port.get_payment("any")
    with pytest.raises(PaymentProviderUnavailableError):
        await driver.port.cancel_payment("any")


def test_create_request_refuses_bad_values() -> None:
    with pytest.raises(ValueError, match="amount"):
        _request(amount=0)
    with pytest.raises(ValueError, match="currency"):
        PaymentCreate(
            payment_id=uuid.uuid4(),
            amount_minor=1,
            currency="USD",
            description="x",
            return_url="https://a.example",
            notification_url="https://a.example",
            expires_at=utc_now(),
        )
    with pytest.raises(ValueError, match="timezone"):
        PaymentCreate(
            payment_id=uuid.uuid4(),
            amount_minor=1,
            currency="KZT",
            description="x",
            return_url="https://a.example",
            notification_url="https://a.example",
            expires_at=datetime(2026, 12, 23, 12, 0),  # noqa: DTZ001 — наивное время намеренно
        )
