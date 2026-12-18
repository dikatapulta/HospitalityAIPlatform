"""Деньги в сроках хранения и «Стереть данные человека» (spec 0108 §5, #1641): поступления запроса
уходят с его лентой, без запроса — через `lost_retention_days` от получения; плательщик-человек
обезличивается, компания с БИН остаётся; ключ повтора 1С остаётся; причины — пометкой (CHECK);
стирание находит плательщика по ИИН и имени; повтор — нули (P-8)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesInquiry, SalesPayment
from hospitality.modules.sales.money_models import (
    ReceiptDirection,
    ReceiptSource,
    ReceiptState,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.scrub import scrub_private_clients
from hospitality.modules.sales.tests.conftest import Hotel, create, hotel_today, rooms_inquiry
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context

IIN = "900101300123"  # пятый разряд 0 — ИИН
BIN = "080440001234"  # пятый разряд 4 — БИН юридического лица


async def _add(hotel: Hotel, row: Any) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            session.add(row)
            await session.flush()
            row_id: uuid.UUID = row.id
    return row_id


async def _get(hotel: Hotel, model: Any, row_id: uuid.UUID) -> Any:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await session.get(model, row_id)


async def _receipt(hotel: Hotel, days_ago: int = 0, **fields: Any) -> uuid.UUID:
    values: dict[str, Any] = {
        "direction": ReceiptDirection.IN,
        "source": ReceiptSource.MANUAL,
        "received_on": hotel_today() - timedelta(days=days_ago),
        "amount": Decimal("50000.00"),
        **fields,
    }
    return await _add(hotel, SalesReceipt(**values))


async def _lost(hotel: Hotel, days_ago: int) -> uuid.UUID:
    inquiry = await create(hotel, rooms_inquiry())
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            row = await session.get(SalesInquiry, inquiry.id)
            assert row is not None
            row.status = sales_api.InquiryStatus.LOST
            row.lost_reason = "other"
            row.closed_at = utc_now() - timedelta(days=days_ago)
    return inquiry.id


async def _run(hotel: Hotel) -> sales_api.SalesRetention:
    with tenant_context(hotel.tenant_id):
        return await sales_api.enforce_sales_retention(utc_now())


async def test_inquiry_receipts_go_with_its_feed_and_the_company_stays(hotel: Hotel) -> None:
    old = await _lost(hotel, 366)
    fresh = await _lost(hotel, 10)
    payment = await _add(
        hotel,
        SalesPayment(
            inquiry_id=old,
            kind=sales_api.PaymentKind.PREPAYMENT,
            amount=Decimal("100000.00"),
            due_date=hotel_today(),
            waived_at=utc_now(),
            waived_by_user_id=hotel.rooms_head.user_id,
            waive_reason="Иван Петров обещал занести наличными",
        ),
    )
    own = await _receipt(
        hotel,
        inquiry_id=old,
        payer_name="Иван Петров",
        payer_bin_iin=IIN,
        purpose="За проживание Петрова",
        external_id="П/п 1",
    )
    company = await _receipt(
        hotel,
        source=ReceiptSource.ACCOUNTING,
        payer_name="ТОО Ромашка",
        payer_bin_iin=BIN,
        purpose="Оплата по счёту 15 за Петрова",
        external_id="1С-77",
        allocated_amount=Decimal("50000.00"),
    )
    await _add(
        hotel,
        SalesReceiptAllocation(
            receipt_id=company,
            payment_id=payment,
            amount=Decimal("50000.00"),
            allocated_by_user_id=hotel.rooms.user_id,
        ),
    )
    repeat = await _receipt(
        hotel,
        source=ReceiptSource.ACCOUNTING,
        state=ReceiptState.DUPLICATE,
        same_as_receipt_id=own,
        payer_name="ПЕТРОВ ИВАН",
        external_id="1С-78",
    )
    kept = await _receipt(hotel, inquiry_id=fresh, payer_name="Иван Петров", payer_bin_iin=IIN)

    first = await _run(hotel)

    assert (first.inquiries_anonymized, first.receipts_anonymized) == (1, 0)
    gone = await _get(hotel, SalesReceipt, own)
    assert (gone.payer_name, gone.payer_bin_iin, gone.purpose, gone.external_id) == (None,) * 4
    assert gone.amount == Decimal("50000.00")  # сделка остаётся отчётам
    left = await _get(hotel, SalesReceipt, company)
    assert (left.payer_name, left.payer_bin_iin, left.purpose, left.external_id) == (
        "ТОО Ромашка",
        BIN,
        None,
        "1С-77",  # ключ повтора: тот же файл 1С не вернёт строку с именем
    )
    twin = await _get(hotel, SalesReceipt, repeat)
    assert (twin.payer_name, twin.external_id) == (None, "1С-78")
    assert (await _get(hotel, SalesPayment, payment)).waive_reason == sales_api.SCRUBBED_REASON
    assert (await _get(hotel, SalesReceipt, kept)).payer_name == "Иван Петров"
    assert await _run(hotel) == sales_api.SalesRetention(0, 0, 0, 0, 0, 0, 0)


async def test_receipt_without_inquiry_goes_after_the_lost_term(hotel: Hotel) -> None:
    foreign = await _receipt(
        hotel,
        400,
        state=ReceiptState.FOREIGN,
        foreign_reason="Сидоров ошибся отелем",
        payer_name="Пётр Сидоров",
        external_id="П/п 9",
    )
    unsorted = await _receipt(
        hotel,
        367,  # дата отеля впереди UTC: строгое «раньше» даёт запас в сутки
        source=ReceiptSource.ACCOUNTING,
        payer_name="ТОО Ромашка",
        payer_bin_iin=BIN,
        purpose="Аванс",
        external_id="1С-5",
    )
    young = await _receipt(hotel, 300, payer_name="Пётр Сидоров", purpose="Аванс")

    first = await _run(hotel)

    assert first.receipts_anonymized == 2
    mark = await _get(hotel, SalesReceipt, foreign)
    assert (mark.state, mark.foreign_reason, mark.payer_name, mark.external_id) == (
        ReceiptState.FOREIGN,
        sales_api.SCRUBBED_REASON,
        None,
        None,
    )
    company = await _get(hotel, SalesReceipt, unsorted)
    assert (company.payer_name, company.purpose) == ("ТОО Ромашка", None)
    assert (await _get(hotel, SalesReceipt, young)).purpose == "Аванс"
    assert (await _run(hotel)).receipts_anonymized == 0


async def test_private_client_takes_receipts_with_his_iin(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        person = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate.model_validate(
                {"kind": "private", "name": "Иван Петров", "bin_iin": IIN}
            ),
        )
    third_party = await create(hotel, rooms_inquiry())  # он заплатил за чужую сделку
    paid = await _receipt(
        hotel, inquiry_id=third_party.id, payer_name="Петров И.", payer_bin_iin=IIN
    )

    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await scrub_private_clients(session, [person.id], utc_now()) == 1

    gone = await _get(hotel, SalesReceipt, paid)
    assert (gone.payer_name, gone.payer_bin_iin, gone.inquiry_id) == (None, None, third_party.id)


async def test_erasure_finds_the_payer_by_iin_and_name(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        person = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate.model_validate(
                {"kind": "private", "name": "Иван Петров", "bin_iin": IIN}
            ),
        )
    by_iin = await _receipt(
        hotel,
        source=ReceiptSource.ACCOUNTING,
        payer_name="ПЕТРОВ И.",
        payer_bin_iin=IIN,
        external_id="1С-1",
    )
    by_name = await _receipt(hotel, payer_name="Иван  Петров", purpose="Аванс за банкет")
    namesake = await _receipt(hotel, payer_name="Иван Петров", payer_bin_iin=BIN)
    query = sales_api.PersonQuery(name="иван петров")

    with tenant_context(hotel.tenant_id):
        found = await sales_api.find_person(query)
        assert [item.id for item in found.clients] == [person.id]
        assert {item.id for item in found.receipts} == {by_iin, by_name}
        assert found.total == 3

        done = await sales_api.erase_person(query, confirm=3)
        assert (done.clients_anonymized, done.receipts_anonymized) == (1, 2)
        assert (await sales_api.find_person(query)).total == 0
        only_iin = await sales_api.find_person(sales_api.PersonQuery(iin=IIN))
        assert only_iin.total == 0

    for receipt_id in (by_iin, by_name):
        gone = await _get(hotel, SalesReceipt, receipt_id)
        assert (gone.payer_name, gone.payer_bin_iin, gone.purpose) == (None, None, None)
    assert (await _get(hotel, SalesReceipt, by_iin)).external_id == "1С-1"
    assert (await _get(hotel, SalesReceipt, namesake)).payer_name == "Иван Петров"  # компания


async def test_erasure_by_iin_finds_a_payer_who_is_not_a_client(hotel: Hotel) -> None:
    paid = await _receipt(hotel, payer_name="Сапарова А.", payer_bin_iin=IIN)
    with tenant_context(hotel.tenant_id):
        found = await sales_api.find_person(sales_api.PersonQuery(iin=IIN))
        assert (found.total, found.clients) == (1, [])
        done = await sales_api.erase_person(sales_api.PersonQuery(iin=IIN), confirm=1)
    assert done.receipts_anonymized == 1
    assert (await _get(hotel, SalesReceipt, paid)).payer_bin_iin is None
