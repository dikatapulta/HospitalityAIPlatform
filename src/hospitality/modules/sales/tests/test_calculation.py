"""Расчёт (spec 0098 §5): сумма по строкам, ночи через границу месяца, подсказки тарифа и
бесплатных номеров."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    configure,
    create,
    hotel_today,
    rooms_inquiry,
)
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context


def _line(**fields: object) -> sales_api.InquiryLineInput:
    return sales_api.InquiryLineInput.model_validate(
        {
            "room_type": "Стандарт",
            "rooms": 10,
            "check_in": date(2027, 3, 30),
            "check_out": date(2027, 4, 2),
            **fields,
        }
    )


def test_total_splits_nights_across_month_boundary() -> None:
    lines = [
        sales_api.InquiryLineRead(position=1, **_line(rate="25000", comp_rooms=1).model_dump()),
        sales_api.InquiryLineRead(
            position=2, **_line(room_type="Люкс", rooms=2, rate="60000.50").model_dump()
        ),
    ]
    total = sales_api.compute_total(lines)
    # (10 − 1) × 25 000 = 225 000 и 2 × 60 000,50 = 120 001 за ночь; ночи 30, 31 марта и 1 апреля.
    assert total.total == Decimal("1035003.00")
    assert [(m.month, m.amount) for m in total.by_month] == [
        (date(2027, 3, 1), Decimal("690002.00")),
        (date(2027, 4, 1), Decimal("345001.00")),
    ]
    assert total.complete
    assert [line.nights for line in total.lines] == [3, 3]


def test_line_without_rate_marks_total_incomplete() -> None:
    lines = [sales_api.InquiryLineRead(position=1, **_line().model_dump())]
    total = sales_api.compute_total(lines)
    assert (total.total, total.complete, total.by_month) == (Decimal("0.00"), False, [])
    assert not sales_api.compute_total([]).complete
    with pytest.raises(ValueError, match="comp_rooms"):
        _line(comp_rooms=11)


def test_comp_rooms_hint() -> None:
    assert sales_api.comp_rooms_hint(SalesConfig(), 40) is None
    rules = SalesConfig(comp_rooms_per=15)
    assert [sales_api.comp_rooms_hint(rules, n) for n in (15, 16, 32, 50)] == [0, 1, 2, 3]


async def test_set_lines_replaces_and_totals(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(12))
    with tenant_context(hotel.tenant_id):
        await sales_api.set_inquiry_lines(hotel.rooms, read.id, [_line(), _line(rooms=2)])
        total = await sales_api.set_inquiry_lines(hotel.rooms, read.id, [_line(rate="20000")])
        assert total.total == Decimal("600000.00")
        assert (await sales_api.inquiry_total(hotel.viewer, read.id)).total == total.total
        with pytest.raises(AppError) as error:
            await sales_api.set_inquiry_lines(hotel.rooms, read.id, [_line()] * 51)
        assert error.value.status_code == 422
        with pytest.raises(AppError) as error:
            await sales_api.set_inquiry_lines(hotel.viewer, read.id, [])
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN


async def test_rate_hint_from_agreement_for_booking_only(hotel: Hotel) -> None:
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="Корпоративный клиент"),
        )
        await sales_api.add_agreement(
            hotel.rooms,
            client.id,
            sales_api.AgreementInput(
                number="Д-7",
                valid_from=today,
                valid_to=today + timedelta(days=365),
                rates=[sales_api.AgreementRate(room_type="Стандарт", rate=Decimal("31000"))],
            ),
        )
        booking = await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(3, client_id=client.id))
        group = await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(30, client_id=client.id))
        on = today + timedelta(days=30)
        assert await sales_api.suggest_rate(
            hotel.rooms, booking.id, room_type=" стандарт ", on_date=on
        ) == Decimal("31000.00")
        assert (
            await sales_api.suggest_rate(hotel.rooms, booking.id, room_type="Люкс", on_date=on)
            is None
        )
        far = today + timedelta(days=400)
        assert (
            await sales_api.suggest_rate(hotel.rooms, booking.id, room_type="Стандарт", on_date=far)
            is None
        )
        assert (
            await sales_api.suggest_rate(hotel.rooms, group.id, room_type="Стандарт", on_date=on)
            is None
        )
    await configure(hotel.tenant_id, group_uses_agreement_rate=True)
    with tenant_context(hotel.tenant_id):
        assert await sales_api.suggest_rate(
            hotel.rooms, group.id, room_type="Стандарт", on_date=on
        ) == Decimal("31000.00")
