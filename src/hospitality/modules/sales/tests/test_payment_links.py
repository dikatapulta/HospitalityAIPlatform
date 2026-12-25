"""«Ссылка на оплату» вехи (spec 0100 §6, §12, #1528): выпуск и повтор, кому не выпускается,
отзыв вслед за действием, оплата — поступлением, а не отметкой; повтор и опоздавшая оплата."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from hospitality.modules.payments import api as payments_api
from hospitality.modules.payments.tests.conftest import FakePayments
from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesPayment
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    Hotel,
    configure,
    create,
    fake_redis,
    hotel_today,
    make_hotel,
    rooms_inquiry,
    signer,
)
from hospitality.modules.sales.tests.test_money import code, confirm, manual, part, payment
from hospitality.modules.sales.tests.test_quotes import (  # noqa: F401  (фикстура letterhead)
    _sent_group,
    draft,
    letterhead,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.events import deliver_pending_events, subscribe
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis, fake_payments  # noqa: F401

D = Decimal
State = sales_api.LinkState
Status = sales_api.InquiryStatus


@pytest.fixture
def links(fake_payments: FakePayments) -> Iterator[FakePayments]:
    """Ссылки раздела включены, провайдер — Fake, подписчики — как у воркера."""
    subscribe(payments_api.PaymentSucceeded, sales_api.receipt_on_link_payment)
    subscribe(payments_api.PaymentAmountDiffers, sales_api.receipt_on_link_payment)
    subscribe(sales_api.SalesReceiptRecorded, sales_api.task_on_receipt)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SALES_PAYMENT_LINKS", "true")
        get_settings.cache_clear()
        yield fake_payments
    get_settings.cache_clear()


async def pay(fake: FakePayments, link_id: uuid.UUID, *, amount: str | None = None) -> None:
    """Клиент заплатил на странице провайдера, уведомление дошло, события доставлены."""
    provider_id = fake.provider_id_for(link_id)
    assert provider_id is not None
    signed = fake.pay(provider_id)
    body, headers = signed.body, signed.headers
    request = fake.payment(provider_id).request
    if amount is not None:
        real = str(request.amount_minor).encode()
        body = body.replace(b'"amount_minor": ' + real, b'"amount_minor": ' + amount.encode())
        headers = {"x-fake-signature": fake._sign(body)}  # noqa: SLF001
    await payments_api.deliver_to_notification_url(request.notification_url, body, headers)
    journal = await payments_api.get_payment(link_id)
    assert journal is not None and journal.status is payments_api.PaymentStatus.PAID
    await deliver_pending_events()  # оплата → поступление
    await deliver_pending_events()  # поступление → задача


async def issued(
    hotel: Hotel, amount: str = "100000"
) -> tuple[sales_api.InquiryRead, sales_api.PaymentRead, sales_api.PaymentLinkRead]:
    read = await create(hotel, rooms_inquiry(20))
    veha = await payment(hotel.rooms, read.id, amount)
    return read, veha, await sales_api.issue_payment_link(hotel.rooms, veha.id)


async def state(hotel: Hotel, inquiry_id: uuid.UUID, payment_id: uuid.UUID) -> list[State]:
    found = await sales_api.inquiry_payment_links(hotel.rooms, inquiry_id)
    return [link.state for link in found[payment_id].links]


async def test_link_is_for_the_milestone_and_repeat_returns_it(
    hotel: Hotel, links: FakePayments
) -> None:
    with tenant_context(hotel.tenant_id):
        read, veha, link = await issued(hotel)
        again = await sales_api.issue_payment_link(hotel.rooms, veha.id)
        assert again == link
        assert links.create_calls == 1
        assert (link.state, link.amount, link.payment_id) == (State.ACTIVE, D(100000), veha.id)
        provider_id = links.provider_id_for(link.id)
        assert provider_id is not None
        request = links.payment(provider_id).request
        assert request.amount_minor == 10_000_000
        assert request.description == f"Предоплата по запросу П-{read.number}"
        # Срок — до конца дня вехи по времени отеля (Алматы, UTC+5).
        assert request.expires_at.isoformat() == f"{hotel_today()}T19:00:00+00:00"
        card = (await sales_api.inquiry_payment_links(hotel.rooms, read.id))[veha.id]
        assert (card.can_issue, [item.url for item in card.links]) == (False, [link.url])
        # «Смотрит» видит ссылку, а выпустить не может; чужой отдел не видит запроса.
        assert (await sales_api.inquiry_payment_links(hotel.viewer, read.id))[veha.id].links
        assert await code(sales_api.issue_payment_link(hotel.viewer, veha.id)) == "ERR-SALES-006"
        assert await code(sales_api.revoke_payment_link(hotel.viewer, link.id)) == "ERR-SALES-006"
        assert await code(sales_api.issue_payment_link(hotel.events, veha.id)) == "ERR-SALES-001"
    other = await make_hotel("hotel-sales-links-other")
    with tenant_context(other.tenant_id):
        assert await code(sales_api.issue_payment_link(other.rooms, veha.id)) == "ERR-SALES-001"
        assert await code(sales_api.revoke_payment_link(other.rooms, link.id)) == "ERR-SALES-001"


async def test_payment_is_a_receipt_not_a_mark(
    hotel: Hotel, links: FakePayments, fake_redis: FakeRateLimitRedis
) -> None:
    staff = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        read, veha, link = await issued(hotel)
        await pay(links, link.id)
        money = await sales_api.inquiry_money(hotel.rooms, read.id)
        [receipt] = money.receipts
        assert (receipt.source, receipt.amount, receipt.created_by_user_id) == (
            sales_api.ReceiptSource.PROVIDER,
            D(100000),
            None,
        )
        # Ни отнесения, ни подтверждения, ни отметки шага: решает человек (P-9).
        assert (money.received, money.allocated, money.confirmed) == (D(100000), D(0), D(0))
        card = await sales_api.get_inquiry(hotel.rooms, read.id)
        assert sales_api.MilestoneKey.PREPAYMENT_RECEIVED not in {m.key for m in card.milestones}
        async with session_scope() as session:
            tasks = list(
                await session.scalars(
                    select(SalesTask).where(SalesTask.rule == sales_api.TaskRule.RECEIPT)
                )
            )
        assert [(t.inquiry_id, t.assignee_user_id) for t in tasks] == [
            (read.id, read.manager_user_id)
        ]
        # Программа подсказывает веху ссылки; человек относит и подтверждает.
        assert receipt.hint is not None
        assert (receipt.hint.payment_id, receipt.hint.reason) == (
            veha.id,
            sales_api.HintReason.PAYMENT_LINK,
        )
        assert await state(hotel, read.id, veha.id) == [State.PAID]
        assert await code(sales_api.issue_payment_link(hotel.rooms, veha.id)) == (
            payments_api.ERR_PAYMENTS_ALREADY_PAID
        )
        allocated = await sales_api.allocate_receipt(
            hotel.rooms, receipt.id, [part(veha.id, "100000")]
        )
        await confirm(staff, allocated)
        assert (await sales_api.list_payments(hotel.rooms, read.id))[0].closed


async def test_repeated_delivery_and_section_switched_off(
    hotel: Hotel, links: FakePayments
) -> None:
    """Повтор события — одно поступление; раздел выключили — деньги всё равно записаны."""
    with tenant_context(hotel.tenant_id):
        read, veha, link = await issued(hotel)
        await configure(hotel.tenant_id, sales_enabled=False)
        await pay(links, link.id)
        event = payments_api.PaymentSucceeded(
            payment_id=link.id,
            purpose=payments_api.PaymentPurpose.SALES_PAYMENT,
            reference_id=veha.id,
            amount_minor=10_000_000,
            currency="KZT",
        )
        await sales_api.receipt_on_link_payment(event)
        order = event.model_copy(update={"purpose": payments_api.PaymentPurpose.ROOM_SERVICE_ORDER})
        await sales_api.receipt_on_link_payment(order)  # чужое назначение — мимо
        await configure(hotel.tenant_id)
        assert len((await sales_api.inquiry_money(hotel.rooms, read.id)).receipts) == 1


@pytest.mark.parametrize(("paid", "over"), [("4000000", D(0)), ("12000000", D(20000))])
async def test_other_amount_is_partial_or_overpaid(
    hotel: Hotel, links: FakePayments, paid: str, over: Decimal
) -> None:
    with tenant_context(hotel.tenant_id):
        read, _, link = await issued(hotel)
        await pay(links, link.id, amount=paid)
        money = await sales_api.inquiry_money(hotel.rooms, read.id)
        assert [r.amount for r in money.receipts] == [D(paid) / 100]
        assert money.overpayment == over


async def test_lost_inquiry_revokes_links_and_late_payment_becomes_tasks(
    hotel: Hotel, links: FakePayments
) -> None:
    lost = sales_api.StatusChange(status=Status.LOST, lost_reason="price")
    with tenant_context(hotel.tenant_id):
        read, veha, _ = await issued(hotel)
        await sales_api.change_inquiry_status(hotel.rooms, read.id, lost)
        assert await state(hotel, read.id, veha.id) == [State.REVOKED]

        # Провайдер молчит: «Отказ» всё равно записан, ссылка живая и карточка это знает.
        late, late_veha, link = await issued(hotel)
        links.unavailable = True
        await sales_api.change_inquiry_status(hotel.rooms, late.id, lost)
        links.unavailable = False
        [shown] = (await sales_api.inquiry_payment_links(hotel.rooms, late.id))[late_veha.id].links
        assert (shown.state, shown.revoke_failed) == (State.ACTIVE, True)

        await pay(links, link.id)
        [receipt] = (await sales_api.inquiry_money(hotel.rooms, late.id)).receipts
        assert receipt.closed_inquiry and receipt.hint is None
        async with session_scope() as session:
            tasks = list(
                await session.scalars(select(SalesTask).where(SalesTask.inquiry_id == late.id))
            )
    # «Оплата по закрытому запросу» — менеджеру и руководителю отдела.
    assert {t.assignee_user_id for t in tasks if t.rule is sales_api.TaskRule.RECEIPT} == {
        late.manager_user_id,
        None,
    }


async def test_settled_inquiry_revokes_links_and_flags_late_payment(
    hotel: Hotel, links: FakePayments
) -> None:
    """«Закрыт» — тоже закрытый: ссылка отзывается, а оплата по неотозванной — с пометкой."""
    with tenant_context(hotel.tenant_id):
        read, _, link = await issued(hotel)
        links.unavailable = True
        for status in (Status.IN_WORK, Status.CONFIRMED, Status.CLOSED):
            await sales_api.change_inquiry_status(
                hotel.rooms, read.id, sales_api.StatusChange(status=status)
            )
        links.unavailable = False
        journal = await payments_api.get_payment(link.id)
        assert journal is not None and journal.cancel_failed_at is not None
        await pay(links, link.id)
        [receipt] = (await sales_api.inquiry_money(hotel.rooms, read.id)).receipts
        assert receipt.closed_inquiry


async def test_manual_revoke_works_on_a_closed_inquiry(hotel: Hotel, links: FakePayments) -> None:
    lost = sales_api.StatusChange(status=Status.LOST, lost_reason="price")
    with tenant_context(hotel.tenant_id):
        read, _, link = await issued(hotel)
        links.unavailable = True
        await sales_api.change_inquiry_status(hotel.rooms, read.id, lost)
        links.unavailable = False
        assert (await sales_api.revoke_payment_link(hotel.rooms, link.id)).state is State.REVOKED


async def test_corrected_milestone_revokes_the_old_sum(hotel: Hotel, links: FakePayments) -> None:
    with tenant_context(hotel.tenant_id):
        read, veha, link = await issued(hotel)
        same = sales_api.PaymentUpdate(amount=D(100000), due_date=veha.due_date, invoice_number="7")
        await sales_api.update_payment(hotel.rooms, veha.id, same)
        assert await state(hotel, read.id, veha.id) == [State.ACTIVE]  # счёт — не условия ссылки
        await sales_api.update_payment(
            hotel.rooms, veha.id, sales_api.PaymentUpdate(amount=D(150000))
        )
        fresh = await sales_api.issue_payment_link(hotel.rooms, veha.id)
        assert (fresh.id != link.id, fresh.amount) == (True, D(150000))
        assert await state(hotel, read.id, veha.id) == [State.REVOKED, State.ACTIVE]


async def test_new_accepted_quote_revokes_links(letterhead: Hotel, links: FakePayments) -> None:
    hotel = letterhead
    yes = sales_api.QuoteAnswer(accepted=True, basis="Письмо клиента")
    with tenant_context(hotel.tenant_id):
        group, v1 = await _sent_group(hotel)
        veha = await payment(hotel.rooms, group.id, "100000")
        await sales_api.issue_payment_link(hotel.rooms, veha.id)
        await sales_api.mark_quote_answer(hotel.rooms, v1.id, yes)
        assert await state(hotel, group.id, veha.id) == [State.ACTIVE]  # первая — не новая цена
        v2 = await sales_api.revise_quote(hotel.rooms, v1.id)
        v2 = await sales_api.save_quote_draft(hotel.rooms, group.id, draft(18))
        await sales_api.submit_quote(hotel.rooms, v2.id)
        await sales_api.approve_quote(hotel.rooms_head, v2.id, sales_api.QuoteApproval())
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        await sales_api.send_quote(hotel.rooms, v2.id)
        assert await state(hotel, group.id, veha.id) == [State.ACTIVE]
        await sales_api.mark_quote_answer(hotel.rooms, v2.id, yes)
        assert await state(hotel, group.id, veha.id) == [State.REVOKED]


async def test_money_from_elsewhere_revokes_link_and_leaves_the_rest(
    hotel: Hotel, links: FakePayments, fake_redis: FakeRateLimitRedis
) -> None:
    staff = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        read, veha, _ = await issued(hotel)
        receipt = await sales_api.record_receipt(hotel.rooms, manual("60000", inquiry_id=read.id))
        allocated = await sales_api.allocate_receipt(
            hotel.rooms, receipt.id, [part(veha.id, "60000")]
        )
        await confirm(staff, allocated)
        card = (await sales_api.inquiry_payment_links(hotel.rooms, read.id))[veha.id]
        assert ([link.state for link in card.links], card.can_issue) == ([State.REVOKED], True)
        rest = await sales_api.issue_payment_link(hotel.rooms, veha.id)
        assert rest.amount == D(40000)  # неотнесённая часть вехи


async def test_who_gets_no_link(hotel: Hotel, links: FakePayments) -> None:
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        company = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Альфа")
        )
        person = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.PRIVATE, name="Частный")
        )
        for client in (company, person):
            await sales_api.add_agreement(
                hotel.rooms,
                client.id,
                sales_api.AgreementInput(
                    number="Д-1", valid_from=today, valid_to=today + timedelta(days=30)
                ),
            )
        by_invoice = await create(hotel, rooms_inquiry(20, client_id=company.id))
        veha = await payment(hotel.rooms, by_invoice.id, "100000")
        assert await code(sales_api.issue_payment_link(hotel.rooms, veha.id)) == (
            sales_api.ERR_SALES_LINK_REFUSED
        )
        links_of = await sales_api.inquiry_payment_links(hotel.rooms, by_invoice.id)
        assert not links_of[veha.id].can_issue

        private = await create(hotel, rooms_inquiry(20, client_id=person.id))
        veha = await payment(hotel.rooms, private.id, "100000")
        assert (await sales_api.inquiry_payment_links(hotel.rooms, private.id))[veha.id].can_issue
        async with session_scope() as session:
            await session.execute(
                update(SalesPayment)
                .where(SalesPayment.id == veha.id)
                .values(due_date=today - timedelta(days=1))
            )
        assert await code(sales_api.issue_payment_link(hotel.rooms, veha.id)) == (
            sales_api.ERR_SALES_DUE_DATE_PAST
        )


async def test_unavailable_provider_and_milestone_changed_while_issuing(
    hotel: Hotel, links: FakePayments, monkeypatch: pytest.MonkeyPatch
) -> None:
    with tenant_context(hotel.tenant_id):
        read = await create(hotel, rooms_inquiry(20))
        veha = await payment(hotel.rooms, read.id, "100000")
        links.unavailable = True
        assert await code(sales_api.issue_payment_link(hotel.rooms, veha.id)) == (
            payments_api.ERR_PAYMENTS_PROVIDER_UNAVAILABLE
        )
        links.unavailable = False
        card = (await sales_api.inquiry_payment_links(hotel.rooms, read.id))[veha.id]
        assert ([link.state for link in card.links], card.can_issue) == ([State.FAILED], True)

        # Пока провайдер отвечал, другой сотрудник поправил сумму: ссылка на старую — отозвана.
        start = payments_api.start_payment

        async def slow(data: payments_api.PaymentStart) -> payments_api.PaymentLinkRead:
            link = await start(data)
            async with session_scope() as session:
                await session.execute(
                    update(SalesPayment).where(SalesPayment.id == veha.id).values(amount=D(5000))
                )
            return link

        monkeypatch.setattr(payments_api, "start_payment", slow)
        assert await code(sales_api.issue_payment_link(hotel.rooms, veha.id)) == (
            sales_api.ERR_SALES_INVALID_TRANSITION
        )
        assert await state(hotel, read.id, veha.id) == [State.FAILED, State.REVOKED]


async def test_switch_off_hides_new_links_and_keeps_paid_ones(
    hotel: Hotel, links: FakePayments, monkeypatch: pytest.MonkeyPatch
) -> None:
    with tenant_context(hotel.tenant_id):
        read, veha, link = await issued(hotel)
        monkeypatch.setenv("ENABLE_SALES_PAYMENT_LINKS", "false")
        get_settings.cache_clear()
        assert not sales_api.payment_links_enabled()
        assert await code(sales_api.issue_payment_link(hotel.rooms, veha.id)) == "ERR-SALES-001"
        assert await state(hotel, read.id, veha.id) == [State.ACTIVE]
        await pay(links, link.id)
        assert len((await sales_api.inquiry_money(hotel.rooms, read.id)).receipts) == 1
