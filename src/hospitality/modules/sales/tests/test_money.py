"""Деньги запроса (spec 0107 §8): поступление — не оплата; снимок порта идемпотентен; повтор
между источниками — «то же поступление», до ответа подтверждение запрещено (042); один перевод на
две вехи двух отделов; распределено больше поступления — 040 и при гонке; подтверждает человек
с полномочием окном подтверждения; чужой отдел и чужой отель — 001."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    Hotel,
    add_member,
    create,
    fake_redis,
    hotel_today,
    make_hotel,
    password,
    rooms_inquiry,
    signer,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

D = Decimal
BIN = "123456789012"


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def payment(
    actor: sales_api.SalesActor,
    inquiry_id: uuid.UUID,
    amount: str,
    *,
    kind: sales_api.PaymentKind = sales_api.PaymentKind.PREPAYMENT,
    invoice: str | None = None,
) -> sales_api.PaymentRead:
    return await sales_api.add_payment(
        actor,
        inquiry_id,
        sales_api.PaymentCreate(
            kind=kind, amount=D(amount), due_date=hotel_today(), invoice_number=invoice
        ),
    )


def manual(amount: str, **fields: Any) -> sales_api.ReceiptCreate:
    return sales_api.ReceiptCreate.model_validate(
        {"received_on": hotel_today(), "amount": D(amount), "basis": "П/п 1", **fields}
    )


def row(external_id: str, amount: str, **fields: Any) -> sales_api.ReceiptIncoming:
    return sales_api.ReceiptIncoming.model_validate(
        {"external_id": external_id, "received_on": hotel_today(), "amount": D(amount), **fields}
    )


def part(payment_id: uuid.UUID, amount: str) -> sales_api.AllocationPart:
    return sales_api.AllocationPart(payment_id=payment_id, amount=D(amount))


async def confirm(
    staff: StaffContext, receipt: sales_api.ReceiptRead, *allocation_ids: uuid.UUID
) -> sales_api.ReceiptRead:
    """Окно «Подтвердить оплату» паролем: все или названные распределения поступления."""
    data = sales_api.AllocationConfirm(
        receipt_id=receipt.id,
        allocation_ids=allocation_ids or tuple(a.id for a in receipt.allocations),
    )
    request = await sales_api.begin_confirm_allocation(staff, data)
    return await sales_api.confirm_allocation(staff, data, password(request))


async def test_port_rows_are_information_not_payment_and_repeat_is_linked(
    hotel: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    read = await create(hotel, rooms_inquiry(20, client_id=None))
    staff = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        actor = await sales_api.load_sales_actor(staff)
        prepayment = await payment(actor, read.id, "100000", invoice="СЧ-15")
        provider = sales_api.ReceiptSource.PROVIDER
        notice = [row("pay-1", "100000", payment_id=prepayment.id)]
        assert (await sales_api.ingest_receipts(provider, notice)).created == 1
        assert (await sales_api.ingest_receipts(provider, notice)).repeated == 1
        onec = [row("1С-7", "100000", payer_bin_iin=BIN, purpose="Оплата по счёту СЧ-15")]
        accounting = sales_api.ReceiptSource.ACCOUNTING
        assert (await sales_api.ingest_receipts(accounting, onec)).created == 1
        assert (await sales_api.ingest_receipts(accounting, onec)) == sales_api.IngestResult(
            created=0, repeated=1
        )
        # Поступление — «Получена информация об оплате»: ни отметки шага, ни оплаты.
        inquiry = await sales_api.get_inquiry(actor, read.id)
        assert sales_api.MilestoneKey.PREPAYMENT_RECEIVED not in {m.key for m in inquiry.milestones}
        assert (await sales_api.list_payments(actor, read.id))[0].confirmed == 0
        money = await sales_api.inquiry_money(actor, read.id)
        assert [r.state_label for r in money.receipts] == ["Получена информация об оплате"]
        onec_read = (
            await sales_api.list_receipts(
                actor, sales_api.SalesDepartment.ROOMS, sales_api.MoneyQueue.NO_INQUIRY
            )
        )[0]
        assert onec_read.hint is not None
        assert (onec_read.hint.payment_id, onec_read.hint.reason) == (
            prepayment.id,
            sales_api.HintReason.INVOICE_NUMBER,
        )
        allocated = await sales_api.allocate_receipt(
            actor, onec_read.id, [part(prepayment.id, "100000")]
        )
        # Отнесён к той же вехе, что уведомление провайдера, — «Похоже на уже учтённое».
        provider_id = money.receipts[0].id
        assert [d.receipt_id for d in allocated.possible_duplicates] == [provider_id]
        assert await code(confirm(staff, allocated)) == sales_api.ERR_SALES_POSSIBLE_DUPLICATE
        await sales_api.link_same_receipt(actor, provider_id, allocated.id)
        confirmed = await confirm(staff, allocated)
        assert confirmed.allocations[0].confirmed_by_user_id == staff.user_id
        money = await sales_api.inquiry_money(actor, read.id)
        assert (money.received, money.confirmed, money.debt) == (D(100000), D(100000), D(0))
        inquiry = await sales_api.get_inquiry(actor, read.id)
        assert sales_api.MilestoneKey.PREPAYMENT_RECEIVED in {m.key for m in inquiry.milestones}
        assert await code(sales_api.allocate_receipt(actor, provider_id, [])) in {
            sales_api.ERR_SALES_RECEIPT_SETTLED,
            "ERR-PLATFORM-002",
        }
        async with session_scope() as session:
            names = list(
                await session.scalars(
                    select(OutboxEvent.event_name).where(
                        OutboxEvent.event_name.in_(
                            ("sales_receipt.recorded", "sales_payment.confirmed")
                        )
                    )
                )
            )
            payloads = list(await session.scalars(select(OutboxEvent.payload)))
    assert sorted(names) == ["sales_payment.confirmed", *["sales_receipt.recorded"] * 2]
    assert not any("amount" in p or "payer_name" in p for p in payloads)


async def test_one_transfer_two_inquiries_and_over_allocation(hotel: Hotel) -> None:
    rooms = await create(hotel, rooms_inquiry(20))
    banquet = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.PHONE,
            summary="Банкет",
            guests_count=80,
        ),
        hotel.events,
    )
    both = await add_member(hotel.tenant_id, ["rooms:member", "events:member"])
    with tenant_context(hotel.tenant_id):
        rooms_payment = await payment(both, rooms.id, "60000")
        banquet_payment = await payment(both, banquet.id, "40000")
        receipt = await sales_api.record_receipt(both, manual("100000"))
        assert (
            await code(
                sales_api.allocate_receipt(hotel.rooms, receipt.id, [part(banquet_payment.id, "1")])
            )
            == sales_api.ERR_SALES_NOT_FOUND
        )  # отдел залов сотрудник номеров не видит
        split = await sales_api.allocate_receipt(
            both, receipt.id, [part(rooms_payment.id, "60000"), part(banquet_payment.id, "40000")]
        )
        assert (split.allocated_amount, len(split.allocations)) == (D(100000), 2)
        assert (await sales_api.inquiry_money(both, rooms.id)).received == D(60000)
        assert (await sales_api.inquiry_money(both, banquet.id)).received == D(40000)

        balances = [
            await payment(both, inquiry.id, "30000", kind=sales_api.PaymentKind.BALANCE)
            for inquiry in (rooms, banquet)
        ]
        second = await sales_api.record_receipt(both, manual("50000", basis="П/п 2"))
        assert await code(
            sales_api.allocate_receipt(both, second.id, [part(balances[0].id, "60000")])
        ) in {"ERR-PLATFORM-002", sales_api.ERR_SALES_OVER_ALLOCATED}
        results = await asyncio.gather(
            *(sales_api.allocate_receipt(both, second.id, [part(b.id, "30000")]) for b in balances),
            return_exceptions=True,
        )
    errors = [r for r in results if isinstance(r, AppError)]
    assert [e.code for e in errors] == [sales_api.ERR_SALES_OVER_ALLOCATED]
    with tenant_context(hotel.tenant_id):
        # Неподтверждённое снимается и возвращает остаток поступления.
        winner = (await sales_api.get_receipt(both, second.id)).allocations[0]
        freed = await sales_api.remove_allocation(both, winner.id)
        assert (freed.allocated_amount, freed.allocations) == (D(0), [])
        assert (await sales_api.inquiry_money(both, rooms.id)).received == D(60000)
        assert (await sales_api.inquiry_money(both, banquet.id)).received == D(40000)


async def test_confirmation_needs_permission_and_stays(
    hotel: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    read = await create(hotel, rooms_inquiry(20))
    accountant = await signer(hotel, ["accountant"])
    viewer = await signer(hotel, ["viewer"])
    events = await signer(hotel, ["events:member"])
    with tenant_context(hotel.tenant_id):
        prepayment = await payment(hotel.rooms, read.id, "100000")
        receipt = await sales_api.record_receipt(hotel.rooms, manual("100000", inquiry_id=read.id))
        assert (
            await code(
                sales_api.allocate_receipt(hotel.accountant, receipt.id, [part(prepayment.id, "1")])
            )
            == sales_api.ERR_SALES_FORBIDDEN
        )  # относит тот, кто ведёт отдел
        allocated = await sales_api.allocate_receipt(
            hotel.rooms, receipt.id, [part(prepayment.id, "100000")]
        )
        assert await code(confirm(viewer, allocated)) == sales_api.ERR_SALES_FORBIDDEN
        assert await code(confirm(events, allocated)) == sales_api.ERR_SALES_NOT_FOUND
        confirmed = await confirm(accountant, allocated)
        assert confirmed.allocations[0].confirmed_by_user_id == accountant.user_id
        assert await code(confirm(accountant, allocated)) == sales_api.ERR_SALES_INVALID_TRANSITION
        allocation_id = confirmed.allocations[0].id
        assert await code(sales_api.remove_allocation(hotel.rooms, allocation_id)) == (
            sales_api.ERR_SALES_ALLOCATION_CONFIRMED
        )
        foreign = await sales_api.record_receipt(hotel.rooms, manual("5000", basis="П/п 9"))
        marked = await sales_api.mark_receipt_foreign(
            hotel.rooms, foreign.id, sales_api.ForeignMark(reason="Ошибся отелем")
        )
        assert marked.state_label == "Не наша оплата"
        assert (
            await code(
                sales_api.allocate_receipt(hotel.rooms, foreign.id, [part(prepayment.id, "1")])
            )
            == sales_api.ERR_SALES_RECEIPT_SETTLED
        )
    other = await make_hotel("hotel-sales-money-other")
    with tenant_context(other.tenant_id):
        assert await code(sales_api.get_receipt(other.rooms, receipt.id)) == (
            sales_api.ERR_SALES_NOT_FOUND
        )


async def test_different_answer_allows_confirmation(
    hotel: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    read = await create(hotel, rooms_inquiry(20))
    staff = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        actor = await sales_api.load_sales_actor(staff)
        prepayment = await payment(actor, read.id, "200000")
        balance = await payment(actor, read.id, "50000", kind=sales_api.PaymentKind.BALANCE)
        first = await sales_api.record_receipt(actor, manual("50000", payer_bin_iin=BIN))
        await sales_api.ingest_receipts(
            sales_api.ReceiptSource.ACCOUNTING, [row("1С-8", "50000", payer_bin_iin=BIN)]
        )
        allocated = await sales_api.allocate_receipt(actor, first.id, [part(balance.id, "50000")])
        assert len(allocated.possible_duplicates) == 1
        await sales_api.mark_receipts_different(
            actor, first.id, allocated.possible_duplicates[0].receipt_id
        )
        assert (await confirm(staff, allocated)).allocations[0].confirmed_at is not None
        # Остаток не закрыт: «Оплата получена» у группы — не шаг, «Предоплата» — не закрыта.
        assert not (await sales_api.list_payments(actor, read.id))[0].closed
        assert prepayment.kind is sales_api.PaymentKind.PREPAYMENT
