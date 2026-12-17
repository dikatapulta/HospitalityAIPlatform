"""Деньги запроса глазами человека (spec 0107 §4–§5, §8): частичная оплата шаг не открывает,
«Продолжить без полной оплаты» — только с `approve_price`; разница с принятым предложением;
переплата видна у клиента, возврат частями закрывает веху возврата, возврат без денег — 044;
задолженность «своих» и отдела; вкладка «Деньги»; оплата по закрытому запросу."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesPayment
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    Hotel,
    create,
    fake_redis,
    hotel_today,
    password,
    rooms_inquiry,
    signer,
)
from hospitality.modules.sales.tests.test_money import code, confirm, manual, part, payment
from hospitality.modules.sales.tests.test_quotes import (  # noqa: F401  (фикстура)
    _sent_group,
    letterhead,
)
from hospitality.shared.db import session_scope
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

D = Decimal
Key = sales_api.MilestoneKey
ROOMS = sales_api.SalesDepartment.ROOMS


async def test_partial_payment_and_continue_without_full(
    letterhead: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    hotel = letterhead
    staff = await signer(hotel, ["rooms:member"])
    yes = sales_api.QuoteAnswer(accepted=True, basis="Письмо клиента")
    with tenant_context(hotel.tenant_id):
        group, quote = await _sent_group(hotel)
        await sales_api.mark_quote_answer(hotel.rooms, quote.id, yes)
        actor = await sales_api.load_sales_actor(staff)
        prepayment = await payment(actor, group.id, "1000000")
        assert prepayment.quote_id == quote.id
        money = await sales_api.inquiry_money(actor, group.id)
        assert (money.accepted_total, money.plan_difference) == (D(3750000), D(2750000))
        receipt = await sales_api.record_receipt(actor, manual("400000", inquiry_id=group.id))
        receipt = await sales_api.allocate_receipt(
            actor, receipt.id, [part(prepayment.id, "400000")]
        )
        await confirm(staff, receipt)
        paid = (await sales_api.list_payments(actor, group.id))[0]
        assert (paid.confirmed, paid.outstanding, paid.closed) == (D(400000), D(600000), False)
        assert Key.PREPAYMENT_RECEIVED not in {
            m.key for m in (await sales_api.get_inquiry(actor, group.id)).milestones
        }
        assert (
            await code(
                sales_api.mark_milestone(
                    actor, group.id, sales_api.MilestoneMark(key=Key.PREPAYMENT_RECEIVED)
                )
            )
            == sales_api.ERR_SALES_INVALID_TRANSITION
        )  # ставят подтверждённые деньги
        waiver = sales_api.PaymentWaiver(reason="Корпоративный клиент, оплата после заезда")
        assert (
            await code(sales_api.continue_without_full_payment(hotel.rooms, prepayment.id, waiver))
            == sales_api.ERR_SALES_FORBIDDEN
        )
        waived = await sales_api.continue_without_full_payment(
            hotel.rooms_head, prepayment.id, waiver
        )
        assert waived.closed and waived.waived_by_user_id == hotel.rooms_head.user_id
        card = await sales_api.get_inquiry(actor, group.id)
        assert Key.PREPAYMENT_RECEIVED in {m.key for m in card.milestones}
        assert (
            await code(
                sales_api.continue_without_full_payment(hotel.rooms_head, prepayment.id, waiver)
            )
            == sales_api.ERR_SALES_INVALID_TRANSITION
        )
        money = await sales_api.inquiry_money(actor, group.id)
        assert (money.due, money.confirmed, money.debt) == (D(1000000), D(400000), D(600000))


async def test_overpayment_and_refund_in_parts(
    hotel: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    staff = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        actor = await sales_api.load_sales_actor(staff)
        client = await sales_api.create_client(
            actor, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Клиент")
        )
    read = await create(hotel, rooms_inquiry(20, client_id=client.id))
    empty = await create(hotel, rooms_inquiry(12))
    refund = sales_api.RefundCreate(amount=D(20000), due_date=hotel_today(), memo_number="З-4")
    with tenant_context(hotel.tenant_id):
        assert await code(sales_api.begin_add_refund(staff, empty.id, refund)) == (
            sales_api.ERR_SALES_REFUND_WITHOUT_MONEY
        )
        prepayment = await payment(actor, read.id, "100000")
        receipt = await sales_api.record_receipt(actor, manual("120000", inquiry_id=read.id))
        receipt = await sales_api.allocate_receipt(
            actor, receipt.id, [part(prepayment.id, "100000")]
        )
        await confirm(staff, receipt)
        assert (await sales_api.inquiry_money(actor, read.id)).overpayment == D(20000)
        # Запрос группы ведёт менеджер по группам: «свои» деньги сотрудника его не включают.
        assert (await sales_api.client_money(actor, client.id)).overpayment == D(0)
        assert (await sales_api.client_money(hotel.rooms_head, client.id)).overpayment == D(20000)

        request = await sales_api.begin_add_refund(staff, read.id, refund)
        back = await sales_api.add_refund(staff, read.id, refund, password(request))
        assert (back.kind, back.memo_number) == (sales_api.PaymentKind.REFUND, "З-4")
        out = sales_api.ReceiptDirection.OUT
        for basis in ("Исх. 1", "Исх. 2"):
            sent = await sales_api.record_receipt(
                actor, manual("10000", inquiry_id=read.id, direction=out, basis=basis)
            )
            assert (
                await code(
                    sales_api.allocate_receipt(actor, sent.id, [part(prepayment.id, "10000")])
                )
                == "ERR-PLATFORM-002"
            )  # исходящий — только к вехе возврата
            sent = await sales_api.allocate_receipt(actor, sent.id, [part(back.id, "10000")])
            await confirm(staff, sent)
        refunds = [
            p
            for p in await sales_api.list_payments(actor, read.id)
            if p.kind is sales_api.PaymentKind.REFUND
        ]
        assert (refunds[0].confirmed, refunds[0].closed) == (D(20000), True)
        money = await sales_api.inquiry_money(actor, read.id)
        assert (money.received, money.refunded, money.overpayment) == (D(100000), D(20000), D(0))


async def test_money_tab_debts_and_closed_inquiry(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))  # менеджер — менеджер по группам
    lost = await create(hotel, rooms_inquiry(12))
    event = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.PHONE,
            summary="Банкет",
            guests_count=60,
        ),
        hotel.events,
    )
    with tenant_context(hotel.tenant_id):
        prepayment = await payment(hotel.rooms, group.id, "50000")
        async with session_scope() as session:
            await session.execute(
                update(SalesPayment)
                .where(SalesPayment.id == prepayment.id)
                .values(due_date=hotel_today() - timedelta(days=3))
            )
        debts = await sales_api.list_debts(hotel.rooms_head, ROOMS)
        assert [(d.payment_id, d.outstanding, d.days_overdue) for d in debts] == [
            (prepayment.id, D(50000), 3)
        ]
        assert await sales_api.list_debts(hotel.rooms, ROOMS) == []  # не свой запрос
        assert len(await sales_api.list_debts(hotel.group_manager, ROOMS)) == 1
        assert len(await sales_api.list_debts(hotel.viewer, ROOMS)) == 1
        assert await code(sales_api.list_debts(hotel.events, ROOMS)) == (
            sales_api.ERR_SALES_NOT_FOUND
        )

        def queue(name: sales_api.MoneyQueue) -> list[str]:
            return [r.external_id or "" for r in tabs[name]]

        await sales_api.record_receipt(hotel.rooms, manual("7000", basis="Без запроса"))
        fresh = await sales_api.record_receipt(
            hotel.rooms, manual("50000", basis="Новое", inquiry_id=group.id)
        )
        tabs = {
            name: await sales_api.list_receipts(hotel.rooms_head, ROOMS, name)
            for name in sales_api.MoneyQueue
        }
        assert queue(sales_api.MoneyQueue.NO_INQUIRY) == ["Без запроса"]
        assert queue(sales_api.MoneyQueue.NEW) == ["Новое"]
        assert queue(sales_api.MoneyQueue.AWAITING_CONFIRMATION) == []
        await sales_api.allocate_receipt(hotel.rooms, fresh.id, [part(prepayment.id, "50000")])
        tabs = {
            name: await sales_api.list_receipts(hotel.rooms_head, ROOMS, name)
            for name in sales_api.MoneyQueue
        }
        assert queue(sales_api.MoneyQueue.NEW) == []
        assert queue(sales_api.MoneyQueue.AWAITING_CONFIRMATION) == ["Новое"]

        await sales_api.change_inquiry_status(
            hotel.rooms,
            lost.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="price"),
        )
        late = await sales_api.record_receipt(
            hotel.rooms, manual("30000", basis="Поздно", inquiry_id=lost.id)
        )
        assert late.closed_inquiry and sales_api.CLOSED_INQUIRY_LABEL == (
            "Оплата по закрытому запросу"
        )
        async with session_scope() as session:
            payloads = list(
                await session.scalars(
                    select(OutboxEvent.payload).where(
                        OutboxEvent.event_name == "sales_receipt.recorded"
                    )
                )
            )
        closed = [p for p in payloads if p["receipt_id"] == str(late.id)]
        assert [p["closed_inquiry"] for p in closed] == [True]
        # «Зал подтверждён» — только при закрытой предоплате (spec 0099 §4).
        assert (
            await code(
                sales_api.mark_milestone(
                    hotel.events, event.id, sales_api.MilestoneMark(key=Key.HALL_CONFIRMED)
                )
            )
            == sales_api.ERR_SALES_INVALID_TRANSITION
        )
