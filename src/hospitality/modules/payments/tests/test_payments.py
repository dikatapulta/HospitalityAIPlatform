"""Журнал платежей (spec 0112 §3–§4, ADR-037): начало и переиспользование ссылки, недоступный
провайдер, уведомления — повтор, раньше ответа на создание, не та сумма; сверка, возврат,
неизменяемость записей и изоляция отелей."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from structlog.testing import capture_logs

from hospitality.modules.payments import api as payments_api
from hospitality.modules.payments import notifications, service
from hospitality.modules.payments.models import Payment, PaymentEvent, PaymentEventKind
from hospitality.modules.payments.notifications import accept_notification
from hospitality.modules.payments.tests.conftest import ORDER_TOTAL, FakePayments, order_payment
from hospitality.platform.models import User
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent, deliver_pending_events, subscribe
from hospitality.shared.ports.payments import PaymentCreate
from hospitality.shared.tenancy import tenant_context

Hotels = tuple[uuid.UUID, uuid.UUID]


async def _staff() -> StaffActor:
    async with platform_session_scope() as session:
        user = User(display_name="Айгерим")
        session.add(user)
        await session.flush()
        return StaffActor(user_id=user.id, display_name="Айгерим", login="aigerim")


async def _events(kind: PaymentEventKind | None = None) -> list[PaymentEvent]:
    async with session_scope() as session:
        query = select(PaymentEvent).order_by(PaymentEvent.recorded_at)
        if kind is not None:
            query = query.where(PaymentEvent.kind == kind)
        return list(await session.scalars(query))


async def _succeeded_in_outbox() -> int:
    async with session_scope() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_name == payments_api.PaymentSucceeded.event_name)
        )
    return int(count or 0)


async def _provider_id(fake: FakePayments, payment_id: uuid.UUID) -> str:
    provider_id = fake.provider_id_for(payment_id)
    assert provider_id is not None
    return provider_id


async def test_start_issues_link_and_reuses_it(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        start = order_payment()
        first = await payments_api.start_payment(start)
        again = await payments_api.start_payment(start)
        assert (again.payment_url, again.payment_id, again.reused) == (
            first.payment_url,
            first.payment_id,
            True,
        )
        assert fake_payments.create_calls == 1
        assert "/payments/fake/" in first.payment_url
        [payment] = await payments_api.list_payments(start.purpose, start.reference_id)
        assert payment.status is payments_api.PaymentStatus.PENDING


async def test_declined_payment_gets_a_new_link(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        start = order_payment()
        first = await payments_api.start_payment(start)
        signed = fake_payments.decline(await _provider_id(fake_payments, first.payment_id))
        assert await accept_notification(signed.body, signed.headers) is True
        second = await payments_api.start_payment(start)
        assert second.payment_id != first.payment_id
        statuses = [
            p.status for p in await payments_api.list_payments(start.purpose, start.reference_id)
        ]
        assert statuses == [payments_api.PaymentStatus.DECLINED, payments_api.PaymentStatus.PENDING]


async def test_unavailable_provider_is_503_and_next_try_is_new_payment(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        start = order_payment()
        fake_payments.unavailable = True
        with pytest.raises(AppError) as error:
            await payments_api.start_payment(start)
        assert (error.value.code, error.value.status_code) == (
            payments_api.ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
            503,
        )
        assert [e.kind for e in await _events()] == [PaymentEventKind.CREATE_FAILED]
        fake_payments.unavailable = False
        link = await payments_api.start_payment(start)
        payments = await payments_api.list_payments(start.purpose, start.reference_id)
        assert [p.status for p in payments] == [
            payments_api.PaymentStatus.FAILED,
            payments_api.PaymentStatus.PENDING,
        ]
        assert payments[1].id == link.payment_id


async def test_paid_notification_publishes_once_and_blocks_new_payment(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        start = order_payment()
        link = await payments_api.start_payment(start)
        signed = fake_payments.pay(await _provider_id(fake_payments, link.payment_id))
        assert await accept_notification(signed.body, signed.headers) is True
        assert await accept_notification(signed.body, signed.headers) is False  # повтор
        assert await _succeeded_in_outbox() == 1
        assert len(await _events(PaymentEventKind.PAID)) == 1
        with pytest.raises(AppError) as error:
            await payments_api.start_payment(start)
        assert error.value.code == payments_api.ERR_PAYMENTS_ALREADY_PAID
    received: list[payments_api.PaymentSucceeded] = []

    async def on_succeeded(event: payments_api.PaymentSucceeded) -> None:
        received.append(event)

    subscribe(payments_api.PaymentSucceeded, on_succeeded)
    assert await deliver_pending_events() >= 1
    assert [(e.payment_id, e.reference_id, e.amount_minor) for e in received] == [
        (link.payment_id, start.reference_id, ORDER_TOTAL)
    ]


async def test_notification_before_create_response_finds_payment(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    """Строка платежа уже есть, провайдер создал платёж, а ответ до нас не дошёл."""
    with tenant_context(hotels[0]):
        async with session_scope() as session:
            payment = Payment(
                id=uuid.uuid4(),
                purpose=payments_api.PaymentPurpose.ROOM_SERVICE_ORDER,
                reference_id=uuid.uuid4(),
                amount_minor=ORDER_TOTAL,
                currency="KZT",
                backend="fake",
            )
            session.add(payment)
        payment_id = payment.id
        start = order_payment(reference_id=payment.reference_id)
        link = await fake_payments.create_payment(
            PaymentCreate(
                payment_id=payment_id,
                amount_minor=ORDER_TOTAL,
                currency="KZT",
                description=start.description,
                return_url=start.return_url,
                notification_url="https://staging.example/payments/notifications/hotel-a",
                expires_at=utc_now() + timedelta(minutes=30),
            )
        )
        signed = fake_payments.pay(link.provider_payment_id)
        assert await accept_notification(signed.body, signed.headers) is True
        [read] = await payments_api.list_payments(start.purpose, start.reference_id)
        assert read.status is payments_api.PaymentStatus.PAID
        assert await _succeeded_in_outbox() == 1


async def test_wrong_amount_is_recorded_but_not_published(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(order_payment())
        provider_id = await _provider_id(fake_payments, link.payment_id)
        signed = fake_payments.pay(provider_id)
        payment = fake_payments.payment(provider_id)
        # Провайдер сообщил другую сумму — подменяем тело и подписываем ключом Fake.
        body = signed.body.replace(str(ORDER_TOTAL).encode(), b"100")
        headers = {"x-fake-signature": fake_payments._sign(body)}  # noqa: SLF001
        assert payment.request.amount_minor == ORDER_TOTAL
        with capture_logs() as logs:
            assert await accept_notification(body, headers) is True
        assert await _succeeded_in_outbox() == 0
        assert any(
            entry.get("error_code") == payments_api.ERR_PAYMENTS_NOT_APPLIED for entry in logs
        )


async def test_bad_signature_is_403(hotels: Hotels, fake_payments: FakePayments) -> None:
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(order_payment())
        signed = fake_payments.pay(await _provider_id(fake_payments, link.payment_id))
        with pytest.raises(AppError) as error:
            await accept_notification(signed.body, {"x-fake-signature": "0" * 64})
        assert (error.value.code, error.value.status_code) == (
            payments_api.ERR_PAYMENTS_BAD_SIGNATURE,
            403,
        )
        assert await _events(PaymentEventKind.PAID) == []


async def test_other_hotel_cannot_see_or_settle_payment(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        start = order_payment()
        link = await payments_api.start_payment(start)
    signed = fake_payments.pay(await _provider_id(fake_payments, link.payment_id))
    with tenant_context(hotels[1]):
        with pytest.raises(AppError) as error:
            await accept_notification(signed.body, signed.headers)
        assert error.value.code == payments_api.ERR_PAYMENTS_NOT_FOUND
        assert await payments_api.list_payments(start.purpose, start.reference_id) == []
    with tenant_context(hotels[0]):
        assert await _events(PaymentEventKind.PAID) == []


async def test_database_refuses_to_change_journal(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    with tenant_context(hotels[0]):
        await payments_api.start_payment(order_payment())
        for table, column in (("payments", "amount_minor"), ("payment_events", "amount_minor")):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with session_scope() as session:
                    await session.execute(text(f"UPDATE {table} SET {column} = 1"))  # noqa: S608


async def test_reconcile_records_payment_whose_notification_was_lost(
    hotels: Hotels, fake_payments: FakePayments, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notifications, "RECONCILE_AFTER", timedelta(0))
    with tenant_context(hotels[0]):
        start = order_payment()
        link = await payments_api.start_payment(start)
        fake_payments.pay(
            await _provider_id(fake_payments, link.payment_id)
        )  # уведомление потеряно
    assert await payments_api.reconcile_pending_payments() == 1
    assert await payments_api.reconcile_pending_payments() == 0  # уже не pending
    with tenant_context(hotels[0]):
        [read] = await payments_api.list_payments(start.purpose, start.reference_id)
        assert read.status is payments_api.PaymentStatus.PAID
        assert await _succeeded_in_outbox() == 1


async def test_reconcile_batch_skips_closed_payments(
    hotels: Hotels, fake_payments: FakePayments, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пачку сверки не занимают закрытые платежи: старый оплачен, у нового уведомление потеряно."""
    monkeypatch.setattr(notifications, "RECONCILE_AFTER", timedelta(0))
    monkeypatch.setattr(notifications, "RECONCILE_BATCH", 1)
    with tenant_context(hotels[0]):
        closed = await payments_api.start_payment(order_payment())
        signed = fake_payments.pay(await _provider_id(fake_payments, closed.payment_id))
        assert await accept_notification(signed.body, signed.headers) is True
        start = order_payment()
        lost = await payments_api.start_payment(start)
        fake_payments.pay(await _provider_id(fake_payments, lost.payment_id))
    assert await payments_api.reconcile_pending_payments() == 1
    with tenant_context(hotels[0]):
        [read] = await payments_api.list_payments(start.purpose, start.reference_id)
    assert read.status is payments_api.PaymentStatus.PAID


async def test_paid_at_orders_two_paid_links_by_payment_not_creation(
    hotels: Hotels, fake_payments: FakePayments, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Новая ссылка выпущена у срока старой, обе оплачены, новая — первой: `paid_at` это видит."""
    monkeypatch.setattr(service, "LINK_REUSE_MARGIN", service.LINK_TTL)
    start = order_payment()
    with tenant_context(hotels[0]):
        old = await payments_api.start_payment(start)
        new = await payments_api.start_payment(start)
        assert (new.reused, new.payment_id != old.payment_id) == (False, True)
        for link in (new, old):
            signed = fake_payments.pay(await _provider_id(fake_payments, link.payment_id))
            assert await accept_notification(signed.body, signed.headers) is True
        first, second = await payments_api.list_payments(start.purpose, start.reference_id)
    assert (first.id, second.id) == (old.payment_id, new.payment_id)  # старые первыми
    assert first.paid_at is not None and second.paid_at is not None
    assert second.paid_at < first.paid_at


async def test_reconcile_is_off_without_online_payments(hotels: Hotels) -> None:
    assert await payments_api.reconcile_pending_payments() == 0


async def test_refund_part_rest_over_and_repeat(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    staff = await _staff()
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(order_payment())
        signed = fake_payments.pay(await _provider_id(fake_payments, link.payment_id))
        await accept_notification(signed.body, signed.headers)
        refund_id = uuid.uuid4()
        part = await payments_api.refund_payment(
            link.payment_id, amount_minor=200_000, refund_id=refund_id, acting_user=staff
        )
        again = await payments_api.refund_payment(
            link.payment_id, amount_minor=200_000, refund_id=refund_id, acting_user=staff
        )
        assert (part.refunded_minor, again.refunded_minor) == (200_000, 200_000)
        with pytest.raises(AppError) as error:
            await payments_api.refund_payment(
                link.payment_id, amount_minor=ORDER_TOTAL, refund_id=uuid.uuid4(), acting_user=staff
            )
        assert error.value.code == payments_api.ERR_PAYMENTS_REFUND_REJECTED
        rest = await payments_api.refund_payment(
            link.payment_id, amount_minor=372_000, refund_id=uuid.uuid4(), acting_user=staff
        )
        assert rest.refunded_minor == ORDER_TOTAL
        refunded = await _events(PaymentEventKind.REFUNDED)
        assert [e.actor_user_id for e in refunded] == [staff.user_id, staff.user_id]


async def test_refund_of_unpaid_is_rejected(
    hotels: Hotels, fake_payments: FakePayments
) -> None:
    staff = await _staff()
    with tenant_context(hotels[0]):
        link = await payments_api.start_payment(order_payment())
        with pytest.raises(AppError) as error:
            await payments_api.refund_payment(
                link.payment_id, amount_minor=100, refund_id=uuid.uuid4(), acting_user=staff
            )
        assert error.value.code == payments_api.ERR_PAYMENTS_REFUND_REJECTED


async def test_start_without_online_payments_is_404(hotels: Hotels) -> None:
    with tenant_context(hotels[0]):
        with pytest.raises(AppError) as error:
            await payments_api.start_payment(order_payment())
        assert (error.value.code, error.value.status_code) == (
            payments_api.ERR_PAYMENTS_DISABLED,
            404,
        )
        assert payments_api.online_payments_enabled() is False
