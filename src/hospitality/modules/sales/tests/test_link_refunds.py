"""«Вернуть клиенту» по оплаченной ссылке (spec 0100 §6, #1528): только сотрудник с
`confirm_payment` окном подтверждения и номером записки; провайдер не вернул — повтор тем же
ключом; деньги закрытого запроса; больше оплаченного не вернуть."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from hospitality.modules.payments import api as payments_api
from hospitality.modules.payments.models import PaymentEvent, PaymentEventKind
from hospitality.modules.payments.tests.conftest import FakePayments
from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales import link_refunds
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    Hotel,
    fake_redis,
    hotel_today,
    make_hotel,
    password,
    signer,
    staff_context,
)
from hospitality.modules.sales.tests.test_money import code, manual, part
from hospitality.modules.sales.tests.test_payment_links import (  # noqa: F401  (фикстура links)
    issued,
    links,
    pay,
)
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis, fake_payments  # noqa: F401

D = Decimal
Queue = sales_api.MoneyQueue
ROOMS = sales_api.SalesDepartment.ROOMS


async def refund(
    staff: StaffContext,
    receipt: sales_api.ReceiptRead,
    data: sales_api.LinkRefundCreate | sales_api.LinkRefundRetry,
) -> sales_api.LinkRefundResult:
    request = await sales_api.begin_link_refund(staff, receipt.id, data)
    return await sales_api.refund_by_link(staff, receipt.id, data, password(request))


def back(amount: str) -> sales_api.LinkRefundCreate:
    return sales_api.LinkRefundCreate(amount=D(amount), memo_number="СЗ-14")


async def paid_receipt(
    hotel: Hotel, fake: FakePayments, amount: str = "100000"
) -> tuple[sales_api.InquiryRead, sales_api.ReceiptRead, sales_api.PaymentLinkRead]:
    read, _, link = await issued(hotel, amount)
    await pay(fake, link.id)
    [receipt] = (await sales_api.inquiry_money(hotel.rooms, read.id)).receipts
    return read, receipt, link


async def test_partial_refund_is_written_everywhere_once(
    hotel: Hotel, links: FakePayments, fake_redis: FakeRateLimitRedis
) -> None:
    accountant = await signer(hotel, ["accountant"])
    with tenant_context(hotel.tenant_id):
        read, receipt, link = await paid_receipt(hotel, links)
        actor = await sales_api.load_sales_actor(accountant)
        state = (await sales_api.receipt_refunds(actor, [receipt.id]))[receipt.id]
        assert (state.refundable, state.pending) == (D(100000), [])

        done = await refund(accountant, receipt, back("30000"))
        assert done.refunded
        journal = await payments_api.get_payment(link.id)
        assert journal is not None and journal.refunded_minor == 3_000_000
        money = await sales_api.inquiry_money(actor, read.id)
        veha = next(p for p in money.payments if p.id == done.payment_id)
        assert (veha.kind, veha.memo_number, veha.confirmed, veha.due_date) == (
            sales_api.PaymentKind.REFUND,
            "СЗ-14",
            D(30000),
            hotel_today(),
        )
        assert (money.received, money.refund_due, money.refunded) == (
            D(70000),
            D(30000),
            D(30000),
        )
        out = next(r for r in money.receipts if r.direction is sales_api.ReceiptDirection.OUT)
        assert out.allocations[0].confirmed_by_user_id == accountant.user_id
        state = (await sales_api.receipt_refunds(actor, [receipt.id, out.id]))[receipt.id]
        assert (state.refundable, state.pending) == (D(70000), [])
        # Повтор сделанного возврата невозможен; больше оставшегося — 044.
        again = sales_api.LinkRefundRetry(refund_id=done.payment_id)
        assert await code(refund(accountant, receipt, again)) == "ERR-SALES-002"
        assert await code(refund(accountant, receipt, back("70001"))) == "ERR-SALES-044"
        # Поступление возврата — не оплата по ссылке: возвращать по нему нечего.
        assert await code(refund(accountant, out, back("1"))) == "ERR-SALES-002"


async def test_refund_needs_a_person_with_permission_and_a_memo(
    hotel: Hotel, links: FakePayments, fake_redis: FakeRateLimitRedis
) -> None:
    viewer = await signer(hotel, ["viewer"])
    events = await signer(hotel, ["events:member"])
    seller = await signer(hotel, ["rooms:member"])
    with pytest.raises(ValueError, match="memo_number"):
        sales_api.LinkRefundCreate.model_validate({"amount": "1"})
    with tenant_context(hotel.tenant_id):
        read, receipt, link = await paid_receipt(hotel, links)
        assert await code(refund(viewer, receipt, back("1"))) == "ERR-SALES-006"
        assert await code(refund(events, receipt, back("1"))) == "ERR-SALES-001"
        assert await sales_api.receipt_refunds(hotel.viewer, [receipt.id]) == {}
        # Окно открыто на одну сумму, а подтверждают другую — подтверждение не проходит.
        request = await sales_api.begin_link_refund(seller, receipt.id, back("1000"))
        assert await code(
            sales_api.refund_by_link(seller, receipt.id, back("90000"), password(request))
        ) == ("ERR-AUTH-017")
        journal = await payments_api.get_payment(link.id)
        assert journal is not None and (journal.refunded_minor, journal.refunds) == (0, ())
        money = await sales_api.inquiry_money(hotel.rooms, read.id)
        assert money.refund_due == 0
    other = await make_hotel("hotel-sales-refund-other")
    stranger = staff_context(other, other.rooms_head)
    with tenant_context(other.tenant_id):
        assert await code(refund(stranger, receipt, back("1"))) == "ERR-SALES-001"


async def test_provider_refusal_keeps_the_debt_and_retry_uses_the_same_key(
    hotel: Hotel, links: FakePayments, fake_redis: FakeRateLimitRedis
) -> None:
    seller = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        read, receipt, link = await paid_receipt(hotel, links)
        actor = await sales_api.load_sales_actor(seller)
        links.unavailable = True
        failed = await refund(seller, receipt, back("100000"))
        assert not failed.refunded
        money = await sales_api.inquiry_money(actor, read.id)
        assert (money.refund_due, money.refunded, money.received) == (D(100000), D(0), D(100000))
        state = (await sales_api.receipt_refunds(actor, [receipt.id]))[receipt.id]
        # Провайдер мог вернуть и не ответить: второй возврат тех же денег не предлагается.
        assert state.refundable == 0
        assert [(p.refund_id, p.amount) for p in state.pending] == [(failed.payment_id, D(100000))]
        assert await code(refund(seller, receipt, back("1"))) == "ERR-SALES-044"

        links.unavailable = False
        retry = sales_api.LinkRefundRetry(refund_id=failed.payment_id)
        done = await refund(seller, receipt, retry)
        assert (done.refunded, done.payment_id) == (True, failed.payment_id)
        async with session_scope() as session:
            refunded = await session.scalar(
                select(func.count())
                .select_from(PaymentEvent)
                .where(PaymentEvent.kind == PaymentEventKind.REFUNDED)
            )
        assert refunded == 1
        money = await sales_api.inquiry_money(actor, read.id)
        assert (money.refunded, money.received) == (D(100000), D(0))
        assert len([p for p in money.payments if p.kind is sales_api.PaymentKind.REFUND]) == 1
        # Вернули всё — в «Новых поступлениях» относить нечего.
        assert await sales_api.list_receipts(hotel.rooms_head, ROOMS, Queue.NEW) == []


async def test_crash_after_provider_refund_is_finished_by_retry(
    hotel: Hotel,
    links: FakePayments,
    fake_redis: FakeRateLimitRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Провайдер вернул, а запись поступления упала: повтор дописывает её без второго возврата."""
    seller = await signer(hotel, ["rooms:member"])

    async def crash(*_: object) -> None:
        raise RuntimeError("database went away")

    with tenant_context(hotel.tenant_id):
        read, receipt, link = await paid_receipt(hotel, links)
        actor = await sales_api.load_sales_actor(seller)
        with monkeypatch.context() as patch:
            patch.setattr(link_refunds, "_record_refund", crash)
            with pytest.raises(RuntimeError):
                await refund(seller, receipt, back("50000"))
        [pending] = (await sales_api.receipt_refunds(actor, [receipt.id]))[receipt.id].pending
        retry = sales_api.LinkRefundRetry(refund_id=pending.refund_id)
        assert (await refund(seller, receipt, retry)).refunded
        journal = await payments_api.get_payment(link.id)
        assert journal is not None and journal.refunded_minor == 5_000_000
        assert (await sales_api.inquiry_money(actor, read.id)).refunded == D(50000)


async def test_transfer_noted_meanwhile_is_not_exceeded(
    hotel: Hotel,
    links: FakePayments,
    fake_redis: FakeRateLimitRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пока провайдер отвечал, к вехе возврата отнесли перевод рукой: возврат провайдера записан
    и ждёт человека, веха не превышена."""
    seller = await signer(hotel, ["rooms:member"])
    refund_payment = payments_api.refund_payment

    with tenant_context(hotel.tenant_id):
        read, receipt, _ = await paid_receipt(hotel, links)
        out = sales_api.ReceiptDirection.OUT
        by_hand = await sales_api.record_receipt(
            hotel.rooms, manual("10000", inquiry_id=read.id, direction=out)
        )

        async def slow(
            payment_id: uuid.UUID,
            *,
            amount_minor: int,
            refund_id: uuid.UUID,
            acting_user: StaffActor,
        ) -> payments_api.RefundRead:
            await sales_api.allocate_receipt(hotel.rooms, by_hand.id, [part(refund_id, "10000")])
            return await refund_payment(
                payment_id, amount_minor=amount_minor, refund_id=refund_id, acting_user=acting_user
            )

        monkeypatch.setattr(payments_api, "refund_payment", slow)
        assert (await refund(seller, receipt, back("10000"))).refunded
        money = await sales_api.inquiry_money(hotel.rooms, read.id)
        returned = [r for r in money.receipts if r.direction is out and r.id != by_hand.id]
        assert [(r.amount, r.allocated_amount) for r in returned] == [(D(10000), D(0))]


async def test_late_payment_of_a_closed_inquiry_is_returned(
    hotel: Hotel, links: FakePayments, fake_redis: FakeRateLimitRedis
) -> None:
    seller = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        read, _, link = await issued(hotel)
        links.unavailable = True
        await sales_api.change_inquiry_status(
            hotel.rooms,
            read.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="price"),
        )
        links.unavailable = False
        await pay(links, link.id)
        [receipt] = (await sales_api.inquiry_money(hotel.rooms, read.id)).receipts
        assert receipt.closed_inquiry
        assert (await refund(seller, receipt, back("100000"))).refunded
        assert (await sales_api.inquiry_money(hotel.rooms, read.id)).received == 0


async def test_unexpected_error_is_not_hidden_as_refusal(
    hotel: Hotel,
    links: FakePayments,
    fake_redis: FakeRateLimitRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seller = await signer(hotel, ["rooms:member"])

    async def broken(*_: object, **__: object) -> None:
        raise AppError(code="ERR-PLATFORM-001", message="boom", status_code=500)

    with tenant_context(hotel.tenant_id):
        _, receipt, _ = await paid_receipt(hotel, links)
        monkeypatch.setattr(payments_api, "refund_payment", broken)
        assert await code(refund(seller, receipt, back("1"))) == "ERR-PLATFORM-001"
