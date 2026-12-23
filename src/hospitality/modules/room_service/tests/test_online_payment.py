"""Онлайн-оплата заказа в номер (spec 0112 §5, ADR-037 п. 3): ссылка на итог заказа,
«Оплачено» по уведомлению без руки сотрудника и строка журнала «автоматически», повтор
события, деньги не на тот заказ (оплачен у двери, отменён, вторая оплата), 010 и 008,
выключенная онлайн-оплата."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

import pytest
from structlog.testing import capture_logs

from hospitality.modules.guests.api import StayCheckIn, check_in
from hospitality.modules.payments import api as payments_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.room_service import api as room_service_api
from hospitality.modules.room_service.api import (
    CartLine,
    ItemWrite,
    OrderPlace,
    OrderStage,
    QuoteRequest,
    RoomServiceCatalog,
    SectionWrite,
)
from hospitality.platform.config import LocalizedText
from hospitality.platform.models import User
from hospitality.platform.staff_actions import AUTOMATIC_ACTIONS, StaffAction, list_staff_actions
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import deliver_pending_events, subscribe
from hospitality.shared.ports.payments import PaymentCreate
from hospitality.shared.tenancy import tenant_context

RESTAURANT = RoomServiceCatalog.RESTAURANT
RETURN_URL = "https://staging.example/g/hotel-a/512/menu#order=x"


class _Signed(Protocol):
    @property
    def body(self) -> bytes: ...

    @property
    def headers(self) -> dict[str, str]: ...


class _ProviderPayment(Protocol):
    @property
    def request(self) -> PaymentCreate: ...


class FakePayments(Protocol):
    """Fake-провайдер из фикстуры `fake_payments` — модуль не импортирует `integrations`
    и в тестах (контракт import-linter); канон `modules/memos/tests/test_attachments.py`."""

    def pay(self, provider_payment_id: str) -> _Signed: ...

    def payment(self, provider_payment_id: str) -> _ProviderPayment: ...

    def provider_id_for(self, payment_id: uuid.UUID) -> str | None: ...


async def _notify(fake: FakePayments, payment_id: uuid.UUID) -> None:
    """Гость оплатил у провайдера; уведомление — по адресу вебхука через `api.py` модуля."""
    provider_id = fake.provider_id_for(payment_id)
    assert provider_id is not None
    signed = fake.pay(provider_id)
    notification_url = fake.payment(provider_id).request.notification_url
    await payments_api.deliver_to_notification_url(notification_url, signed.body, signed.headers)


@dataclass(frozen=True)
class Stand:
    tenant_id: uuid.UUID
    stay_id: uuid.UUID
    neighbour_stay_id: uuid.UUID
    lagman: uuid.UUID


@pytest.fixture
async def stand(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> Stand:
    tenant_a, _ = two_tenants
    with tenant_context(tenant_a):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="fnb", name="F&B")
        )
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="supply", name="Снабжение")
        )
        stays = [
            await check_in(
                StayCheckIn(
                    room_number=room,
                    check_out_at=utc_now() + timedelta(days=2),
                    guest_display_name="Wang Li",
                )
            )
            for room in ("512", "514")
        ]
        mains = await room_service_api.create_section(
            RESTAURANT, SectionWrite(names=LocalizedText(en="Mains", ru="Горячее"))
        )
        names = LocalizedText(en="Lagman", ru="Лагман")
        lagman = await room_service_api.create_item(
            ItemWrite(section_id=mains.id, names=names, price_minor=340_000)
        )
        await room_service_api.set_accepting(RESTAURANT, True)
    return Stand(tenant_a, stays[0].stay.id, stays[1].stay.id, lagman.id)


async def _order(stand: Stand) -> room_service_api.OrderRead:
    lines = [CartLine(item_id=stand.lagman, quantity=1)]
    total = (
        await room_service_api.quote(QuoteRequest(catalog=RESTAURANT, lines=lines))
    ).total_minor
    placed = await room_service_api.place_order(
        OrderPlace(
            catalog=RESTAURANT,
            stay_id=stand.stay_id,
            guest_identity_id=uuid.uuid4(),
            client_order_key=uuid.uuid4().hex,
            guest_language="ru",
            lines=lines,
            expected_total_minor=total,
        )
    )
    return placed.order


async def _pay_online(
    fake: FakePayments, stand: Stand, order: room_service_api.OrderRead
) -> payments_api.PaymentLinkRead:
    """Гость жмёт «Оплатить онлайн» и платит; уведомление доходит, событие — подписчику."""
    link = await room_service_api.start_online_payment(
        order.id, stand.stay_id, description="Заказ в номер #1", return_url=RETURN_URL
    )
    await _notify(fake, link.payment_id)
    return link


async def _deliver() -> None:
    subscribe(payments_api.PaymentSucceeded, room_service_api.on_payment_succeeded)
    await deliver_pending_events()


async def _waiter() -> requests_api.ActingUser:
    async with platform_session_scope() as session:
        user = User(display_name="Айгерим")
        session.add(user)
        await session.flush()
        return requests_api.ActingUser(user_id=user.id, display_name="Айгерим")


async def _journal() -> list[StaffAction]:
    rows = await list_staff_actions(
        day_start=utc_now() - timedelta(hours=1),
        day_end=utc_now() + timedelta(hours=1),
        actor_login=None,
        actions=None,
        limit=50,
        offset=0,
    )
    return [row.action for row in rows]


async def test_online_payment_marks_order_paid_without_staff(
    stand: Stand, fake_payments: FakePayments
) -> None:
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        link = await _pay_online(fake_payments, stand, order)
        assert (
            fake_payments.payment(
                fake_payments.provider_id_for(link.payment_id) or ""
            ).request.amount_minor
            == order.total_minor
        )
    await _deliver()
    with tenant_context(stand.tenant_id):
        paid = await room_service_api.get_order_for_stay(order.id, stand.stay_id)
        request = await requests_api.get_request(order.request_id)
        journal = await _journal()
    assert (paid.stage, paid.paid_online) == (OrderStage.PAID, True)
    assert request.paid_by_display_name == requests_api.ONLINE_PAYMENT_DISPLAY_NAME
    assert request.status is requests_api.RequestStatus.NEW  # ещё не взят — «Взять заказ»
    assert journal.count(StaffAction.REQUEST_PAID_ONLINE) == 1
    assert StaffAction.REQUEST_PAID_ONLINE in AUTOMATIC_ACTIONS


async def test_redelivered_event_marks_once(
    stand: Stand, fake_payments: FakePayments
) -> None:
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        link = await _pay_online(fake_payments, stand, order)
    await _deliver()
    event = payments_api.PaymentSucceeded(
        payment_id=link.payment_id,
        purpose=payments_api.PaymentPurpose.ROOM_SERVICE_ORDER,
        reference_id=order.id,
        amount_minor=order.total_minor,
        currency="KZT",
    )
    with tenant_context(stand.tenant_id), capture_logs() as logs:
        await room_service_api.on_payment_succeeded(event)
        assert (await _journal()).count(StaffAction.REQUEST_PAID_ONLINE) == 1
    assert not [e for e in logs if e.get("error_code") == "ERR-PAYMENTS-006"]  # не ложный алерт


async def test_paid_at_door_first_leaves_mark_and_alerts(
    stand: Stand, fake_payments: FakePayments
) -> None:
    waiter = await _waiter()
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        link = await room_service_api.start_online_payment(
            order.id, stand.stay_id, description="Заказ в номер #1", return_url=RETURN_URL
        )
        await requests_api.change_request_status(
            order.request_id, requests_api.RequestStatus.IN_PROGRESS, acting_user=waiter
        )
        await room_service_api.mark_order_paid(order.id, acting_user=waiter)
        await _notify(fake_payments, link.payment_id)
    with capture_logs() as logs:
        await _deliver()
    with tenant_context(stand.tenant_id):
        request = await requests_api.get_request(order.request_id)
    assert (request.paid_online, request.paid_by_display_name) == (False, "Айгерим")
    assert [e.get("reason") for e in logs if e.get("error_code") == "ERR-PAYMENTS-006"] == [
        "order_closed_or_paid_at_door"
    ]


async def test_cancelled_order_paid_online_alerts(
    stand: Stand, fake_payments: FakePayments
) -> None:
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        link = await room_service_api.start_online_payment(
            order.id, stand.stay_id, description="Заказ в номер #1", return_url=RETURN_URL
        )
        await room_service_api.cancel_order_by_guest(order.id, stand.stay_id)
        await _notify(fake_payments, link.payment_id)
    with capture_logs() as logs:
        await _deliver()
    with tenant_context(stand.tenant_id):
        cancelled = await room_service_api.get_order_for_stay(order.id, stand.stay_id)
    assert (cancelled.stage, cancelled.paid_at) == (OrderStage.CANCELLED, None)
    assert any(e.get("error_code") == "ERR-PAYMENTS-006" for e in logs)


async def test_second_online_payment_is_not_applied(
    stand: Stand, fake_payments: FakePayments
) -> None:
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        first = await _pay_online(fake_payments, stand, order)
    await _deliver()
    second = payments_api.PaymentSucceeded(
        payment_id=uuid.uuid4(),
        purpose=payments_api.PaymentPurpose.ROOM_SERVICE_ORDER,
        reference_id=order.id,
        amount_minor=order.total_minor,
        currency="KZT",
    )
    with tenant_context(stand.tenant_id), capture_logs() as logs:
        await room_service_api.on_payment_succeeded(second)
    assert first.payment_id != second.payment_id
    assert [e.get("reason") for e in logs if e.get("error_code") == "ERR-PAYMENTS-006"] == [
        "second_online_payment"
    ]


async def test_new_link_paid_before_old_alerts_on_old(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Две живые ссылки (новая выпущена за `LINK_REUSE_MARGIN` до срока старой), гость оплатил
    обе, новую — первой: отметку ставит она, алерт — оплате старой, повтор новой — без алерта."""
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
    now = utc_now()

    def _paid(created_minutes_ago: int, paid_minutes_ago: int) -> payments_api.PaymentRead:
        return payments_api.PaymentRead(
            id=uuid.uuid4(),
            purpose=payments_api.PaymentPurpose.ROOM_SERVICE_ORDER,
            reference_id=order.id,
            amount_minor=order.total_minor,
            currency="KZT",
            status=payments_api.PaymentStatus.PAID,
            paid_minor=order.total_minor,
            refunded_minor=0,
            provider_payment_id=None,
            created_at=now - timedelta(minutes=created_minutes_ago),
            paid_at=now - timedelta(minutes=paid_minutes_ago),
        )

    old, new = _paid(created_minutes_ago=29, paid_minutes_ago=1), _paid(1, 2)

    async def _both_paid(*_: object) -> list[payments_api.PaymentRead]:
        return [old, new]  # `list_payments` — старые первыми

    monkeypatch.setattr(payments_api, "list_payments", _both_paid)

    def _event(payment: payments_api.PaymentRead) -> payments_api.PaymentSucceeded:
        return payments_api.PaymentSucceeded(
            payment_id=payment.id,
            purpose=payments_api.PaymentPurpose.ROOM_SERVICE_ORDER,
            reference_id=order.id,
            amount_minor=order.total_minor,
            currency="KZT",
        )

    with tenant_context(stand.tenant_id), capture_logs() as logs:
        await room_service_api.on_payment_succeeded(_event(new))
        await room_service_api.on_payment_succeeded(_event(old))
        await room_service_api.on_payment_succeeded(_event(new))  # повтор доставки
        paid = await room_service_api.get_order_for_stay(order.id, stand.stay_id)
    alerts = [e for e in logs if e.get("error_code") == "ERR-PAYMENTS-006"]
    assert (paid.stage, paid.paid_online) == (OrderStage.PAID, True)
    assert [(e.get("payment_id"), e.get("reason")) for e in alerts] == [
        (str(old.id), "second_online_payment")
    ]


async def test_paid_or_foreign_order_cannot_start_payment(
    stand: Stand, fake_payments: FakePayments
) -> None:
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        with pytest.raises(AppError) as foreign:
            await room_service_api.start_online_payment(
                order.id, stand.neighbour_stay_id, description="x", return_url=RETURN_URL
            )
        await _pay_online(fake_payments, stand, order)
    await _deliver()
    with tenant_context(stand.tenant_id), pytest.raises(AppError) as paid:
        await room_service_api.start_online_payment(
            order.id, stand.stay_id, description="x", return_url=RETURN_URL
        )
    assert foreign.value.code == room_service_api.ERR_ROOMSERVICE_ORDER_NOT_FOUND
    assert (paid.value.code, paid.value.status_code) == (
        room_service_api.ERR_ROOMSERVICE_NOT_PAYABLE_ONLINE,
        409,
    )


async def test_without_online_payments_door_payment_stays(stand: Stand) -> None:
    with tenant_context(stand.tenant_id):
        order = await _order(stand)
        with pytest.raises(AppError) as error:
            await room_service_api.start_online_payment(
                order.id, stand.stay_id, description="x", return_url=RETURN_URL
            )
        still = await room_service_api.get_order_for_stay(order.id, stand.stay_id)
    assert error.value.code == payments_api.ERR_PAYMENTS_DISABLED
    assert still.stage is OrderStage.SENT
