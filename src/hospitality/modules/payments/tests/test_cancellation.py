"""Отзыв ссылки, срок от потребителя и оплата на другую сумму (spec 0112 §4, spec 0100 §6)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from hospitality.modules.payments import api as payments_api
from hospitality.modules.payments import notifications
from hospitality.modules.payments.models import PaymentEvent, PaymentEventKind, PaymentEventSource
from hospitality.modules.payments.notifications import accept_notification
from hospitality.modules.payments.tests.conftest import FakePayments
from hospitality.platform.models import User
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import deliver_pending_events, subscribe
from hospitality.shared.ports.payments import PaymentCapability
from hospitality.shared.tenancy import tenant_context

Hotels = tuple[uuid.UUID, uuid.UUID]
Status = payments_api.PaymentStatus
AMOUNT = 10_000_000


async def _seller() -> uuid.UUID:
    async with platform_session_scope() as session:
        user = User(display_name="Менеджер")
        session.add(user)
        await session.flush()
        return user.id


def _sales(
    amount: int = AMOUNT, reference_id: uuid.UUID | None = None, actor: uuid.UUID | None = None
) -> payments_api.PaymentStart:
    return payments_api.PaymentStart(
        purpose=payments_api.PaymentPurpose.SALES_PAYMENT,
        reference_id=reference_id or uuid.uuid4(),
        amount_minor=amount,
        currency="KZT",
        description="Предоплата по запросу П-12",
        return_url="https://staging.example/payments/return",
        expires_at=utc_now() + timedelta(days=20),
        actor_user_id=actor,
    )


async def _events(payment_id: uuid.UUID, kind: PaymentEventKind) -> list[PaymentEvent]:
    async with session_scope() as session:
        return list(
            await session.scalars(
                select(PaymentEvent).where(
                    PaymentEvent.payment_id == payment_id, PaymentEvent.kind == kind
                )
            )
        )


async def test_link_keeps_consumer_expiry_and_author_and_is_cancelled_once(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    seller = await _seller()
    with tenant_context(hotels[0]):
        start = _sales(actor=seller)
        link = await payments_api.start_payment(start)
        assert link.expires_at == start.expires_at
        [issued] = await _events(link.payment_id, PaymentEventKind.LINK_ISSUED)
        assert (issued.source, issued.actor_user_id) == (PaymentEventSource.STAFF, seller)

        cancelled = await payments_api.cancel_payment(link.payment_id, actor_user_id=seller)
        again = await payments_api.cancel_payment(link.payment_id, actor_user_id=seller)
        assert cancelled == again
        assert (cancelled.status, cancelled.closed_at is not None) == (Status.CANCELLED, True)
        assert not cancelled.is_open(utc_now())
        assert len(await _events(link.payment_id, PaymentEventKind.CANCELLED)) == 1
        # Отозванная ссылка не переиспользуется: следующая — новый платёж.
        fresh = await payments_api.start_payment(start)
        assert fresh.payment_id != link.payment_id


@pytest.mark.parametrize("why", ["unavailable", "unsupported"])
async def test_failed_cancel_leaves_link_payable(
    hotels: Hotels, fake_payments: FakePayments, why: str
) -> None:
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(_sales())
        if why == "unavailable":
            fake_payments.unavailable = True
        else:
            fake_payments.capabilities = frozenset()
        read = await payments_api.cancel_payment(link.payment_id)
        assert (read.status, read.is_open(utc_now())) == (Status.PENDING, True)
        assert read.cancel_failed_at is not None
        # Провайдер ожил — тот же отзыв проходит.
        fake_payments.unavailable = False
        fake_payments.capabilities = frozenset(PaymentCapability)
        assert (await payments_api.cancel_payment(link.payment_id)).status is Status.CANCELLED


async def test_payment_made_before_cancel_is_recorded_as_paid(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    """Клиент заплатил, уведомление ещё в пути, а ссылку отзывают: оплата не теряется."""
    received: list[payments_api.PaymentSucceeded] = []

    async def on_succeeded(event: payments_api.PaymentSucceeded) -> None:
        received.append(event)

    subscribe(payments_api.PaymentSucceeded, on_succeeded)
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(_sales())
        provider_id = fake_payments.provider_id_for(link.payment_id)
        assert provider_id is not None
        signed = fake_payments.pay(provider_id)
        read = await payments_api.cancel_payment(link.payment_id)
        assert (read.status, read.paid_minor) == (Status.PAID, AMOUNT)
        assert await accept_notification(signed.body, signed.headers) is False  # уже записано
    await deliver_pending_events()
    assert [event.payment_id for event in received] == [link.payment_id]


async def test_other_amount_gets_its_own_link(hotels: Hotels, fake_payments: FakePayments) -> None:
    """Веху поправили: прежняя ссылка на старую сумму новой не заменяет."""
    with tenant_context(hotels[0]):
        reference_id = uuid.uuid4()
        old = await payments_api.start_payment(_sales(reference_id=reference_id))
        new = await payments_api.start_payment(_sales(AMOUNT * 2, reference_id))
        assert (new.reused, new.payment_id == old.payment_id) == (False, False)
        found = await payments_api.list_payments_by_reference(
            payments_api.PaymentPurpose.SALES_PAYMENT, [reference_id, uuid.uuid4()]
        )
        assert [p.amount_minor for p in found[reference_id]] == [AMOUNT, AMOUNT * 2]
        assert list(found) == [reference_id]


async def test_different_amount_is_a_fact_for_consumers_that_want_it(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    received: list[payments_api.PaymentAmountDiffers] = []

    async def on_differs(event: payments_api.PaymentAmountDiffers) -> None:
        received.append(event)

    subscribe(payments_api.PaymentAmountDiffers, on_differs)
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(_sales())
        provider_id = fake_payments.provider_id_for(link.payment_id)
        assert provider_id is not None
        body = fake_payments.pay(provider_id).body.replace(str(AMOUNT).encode(), b"4000000")
        headers = {"x-fake-signature": fake_payments._sign(body)}  # noqa: SLF001
        assert await accept_notification(body, headers) is True
    await deliver_pending_events()
    assert [(e.amount_minor, e.expected_minor) for e in received] == [(4_000_000, AMOUNT)]


async def test_reconcile_watches_a_long_link_until_after_its_expiry(
    hotels: Hotels, fake_payments: FakePayments, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ссылка на 20 дней: потерянное уведомление находится и на десятый день, а не только в
    первые двое суток."""
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(_sales())
        provider_id = fake_payments.provider_id_for(link.payment_id)
        assert provider_id is not None
        fake_payments.pay(provider_id)
    later = utc_now() + timedelta(days=10)
    monkeypatch.setattr(notifications, "utc_now", lambda: later)
    assert await payments_api.reconcile_pending_payments() == 1
    with tenant_context(hotels[0]):
        paid = await payments_api.get_payment(link.payment_id)
    assert paid is not None and paid.status is Status.PAID


async def test_other_hotel_cannot_cancel(hotels: Hotels, fake_payments: FakePayments) -> None:
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(_sales())
    with tenant_context(hotels[1]):
        assert await payments_api.get_payment(link.payment_id) is None
        with pytest.raises(AppError) as error:
            await payments_api.cancel_payment(link.payment_id)
        assert error.value.code == payments_api.ERR_PAYMENTS_NOT_FOUND
    with tenant_context(hotels[0]):
        read = await payments_api.get_payment(link.payment_id)
    assert read is not None and read.status is Status.PENDING
