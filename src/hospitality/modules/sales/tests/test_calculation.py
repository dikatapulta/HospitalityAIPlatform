"""Подсказки расчёта (spec 0098 §5): тариф из договора и бесплатные номера. Суммы строк —
`test_quote_rules.py`: расчёт теперь — черновик коммерческого предложения (spec 0106)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    configure,
    hotel_today,
    rooms_inquiry,
)
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.tenancy import tenant_context


def test_comp_rooms_hint() -> None:
    assert sales_api.comp_rooms_hint(SalesConfig(), 40) is None
    rules = SalesConfig(comp_rooms_per=15)
    assert [sales_api.comp_rooms_hint(rules, n) for n in (15, 16, 32, 50)] == [0, 1, 2, 3]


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
