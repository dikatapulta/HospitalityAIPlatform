"""Клиенты и договор, вехи оплаты, изоляция отелей (spec 0098 §3, §9, §11)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    configure,
    create,
    hotel_today,
    make_hotel,
    rooms_inquiry,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

REMEMBER = "Директор не ест острое, звонить после 15:00"


D = Decimal


async def test_client_remember_is_encrypted(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(
                kind=sales_api.ClientKind.COMPANY,
                name="ТОО Ромашка",
                bin_iin="123456789012",
                remember=REMEMBER,
            ),
        )
        async with session_scope() as session:
            stored = await session.scalar(select(SalesClient).where(SalesClient.id == client.id))
        assert stored is not None and stored.remember_ciphertext is not None
        assert REMEMBER.encode() not in stored.remember_ciphertext
        assert (await sales_api.get_client(hotel.events, client.id)).remember == REMEMBER
        # «Смотрит» видит клиента, но не «Что помнить» (spec 0108 §3).
        assert (await sales_api.get_client(hotel.viewer, client.id)).remember is None
        cleared = await sales_api.update_client(
            hotel.events, client.id, sales_api.ClientUpdate(remember=None, name="ТОО Ромашка 2")
        )
        assert (cleared.remember, cleared.name) == (None, "ТОО Ромашка 2")
        assert [c.id for c in await sales_api.list_clients(hotel.viewer)] == [client.id]
    with pytest.raises(ValueError, match="bin_iin"):
        sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="X", bin_iin="12345")
    with pytest.raises(ValueError, match="name cannot be cleared"):
        sales_api.ClientUpdate(name=None)


async def test_client_rules(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await sales_api.create_client(
                hotel.viewer, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="X")
            )
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        with pytest.raises(AppError) as error:
            await sales_api.create_client(
                hotel.rooms,
                sales_api.ClientCreate(
                    kind=sales_api.ClientKind.COMPANY, name="X", segment_key="it"
                ),
            )
        assert error.value.code == sales_api.ERR_SALES_SETTING_MISSING
        with pytest.raises(AppError) as error:
            await sales_api.create_client(
                hotel.rooms,
                sales_api.ClientCreate(
                    kind=sales_api.ClientKind.COMPANY,
                    name="X",
                    manager_user_id=hotel.viewer.user_id,
                ),
            )
        assert error.value.status_code == 422
    await configure(
        hotel.tenant_id,
        client_segments=[{"key": "it", "label": "IT"}],
        client_sources=[{"key": "expo", "label": "Выставка"}],
    )
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(
                kind=sales_api.ClientKind.COMPANY,
                name="X",
                segment_key="it",
                source_key="expo",
                manager_user_id=hotel.events.user_id,
            ),
        )
        with pytest.raises(AppError) as error:
            await sales_api.update_client(
                hotel.rooms, client.id, sales_api.ClientUpdate(source_key="radio")
            )
        assert error.value.code == sales_api.ERR_SALES_SETTING_MISSING
        with pytest.raises(AppError) as error:
            await sales_api.get_client(hotel.rooms, uuid.uuid4())
        assert error.value.code == sales_api.ERR_SALES_NOT_FOUND


async def test_contacts_and_agreements(hotel: Hotel) -> None:
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.AGENCY, name="Агентство")
        )
        contact = await sales_api.add_contact(
            hotel.rooms,
            client.id,
            sales_api.ContactInput(full_name="Контакт", phone="+7 701 000 00 00", language="kk"),
        )
        updated = await sales_api.update_contact(
            hotel.rooms, contact.id, sales_api.ContactInput(full_name="Контакт", email="a@b.kz")
        )
        assert (updated.phone, updated.email) == (None, "a@b.kz")
        assert [c.id for c in await sales_api.list_contacts(hotel.viewer, client.id)] == [
            contact.id
        ]
        agreement = await sales_api.add_agreement(
            hotel.rooms,
            client.id,
            sales_api.AgreementInput(
                number="Д-1",
                valid_from=today,
                valid_to=today + timedelta(days=180),
                rates=[sales_api.AgreementRate(room_type="Стандарт", rate=Decimal("30000.50"))],
                commission_percent=Decimal("10"),
            ),
        )
        assert agreement.rates[0].rate == Decimal("30000.50")
        listed = await sales_api.list_agreements(hotel.viewer, client.id)
        assert [a.id for a in listed] == [agreement.id]
        with pytest.raises(AppError) as error:
            await sales_api.update_contact(
                hotel.rooms, uuid.uuid4(), sales_api.ContactInput(full_name="Нет")
            )
        assert error.value.code == sales_api.ERR_SALES_NOT_FOUND
    with pytest.raises(ValueError, match="one rate per room type"):
        sales_api.AgreementInput(
            number="Д-2",
            valid_from=today,
            valid_to=today,
            rates=[
                sales_api.AgreementRate(room_type="Люкс", rate=Decimal(1)),
                sales_api.AgreementRate(room_type="люкс", rate=Decimal(2)),
            ],
        )


async def test_payments(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(30))
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await sales_api.add_payment(
                hotel.rooms,
                read.id,
                sales_api.PaymentCreate(
                    kind=sales_api.PaymentKind.PREPAYMENT,
                    amount=Decimal("100"),
                    due_date=today - timedelta(days=1),
                ),
            )
        assert error.value.code == sales_api.ERR_SALES_DUE_DATE_PAST
        payment = await sales_api.add_payment(
            hotel.rooms,
            read.id,
            sales_api.PaymentCreate(
                kind=sales_api.PaymentKind.PREPAYMENT,
                amount=Decimal("500000"),
                due_date=today,
                invoice_number=" 77 ",
            ),
        )
        # Отметки «оплачено» нет: оплачено — подтверждённые распределения (spec 0107 §3).
        assert (payment.confirmed, payment.closed, payment.invoice_number) == (D(0), False, "77")
        with pytest.raises(ValueError, match="refund is created with confirmation"):
            sales_api.PaymentCreate(
                kind=sales_api.PaymentKind.REFUND, amount=Decimal("1"), due_date=today
            )
        changed = await sales_api.update_payment(
            hotel.rooms, payment.id, sales_api.PaymentUpdate(amount=Decimal("400000"))
        )
        assert (changed.amount, changed.due_date) == (Decimal("400000"), today)
        await sales_api.change_inquiry_status(
            hotel.rooms,
            read.id,
            sales_api.StatusChange(
                status=sales_api.InquiryStatus.LOST, lost_reason="trip_cancelled"
            ),
        )
        with pytest.raises(AppError) as error:
            await sales_api.add_payment(
                hotel.rooms,
                read.id,
                sales_api.PaymentCreate(
                    kind=sales_api.PaymentKind.BALANCE, amount=Decimal("1"), due_date=today
                ),
            )
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        kinds = [p.kind for p in await sales_api.list_payments(hotel.viewer, read.id)]
        assert kinds == [sales_api.PaymentKind.PREPAYMENT]
        with pytest.raises(AppError) as error:
            await sales_api.update_payment(
                hotel.rooms, uuid.uuid4(), sales_api.PaymentUpdate(due_date=today)
            )
        assert error.value.code == sales_api.ERR_SALES_NOT_FOUND


async def test_other_hotel_sees_nothing(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="Клиент А")
        )
    other = await make_hotel("hotel-sales-other")
    with tenant_context(other.tenant_id):
        assert await sales_api.list_inquiries(other.viewer) == []
        assert await sales_api.list_clients(other.viewer) == []
        for call in (
            sales_api.get_inquiry(other.rooms, read.id),
            sales_api.get_link_card(other.rooms, read.id),
            sales_api.get_client(other.rooms, client.id),
            sales_api.get_client_requisites(other.rooms, client.id),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == sales_api.ERR_SALES_NOT_FOUND
        for data in (
            rooms_inquiry(client_id=client.id),
            rooms_inquiry(payer_client_id=client.id),
            rooms_inquiry(recipient_client_id=client.id),
        ):
            with pytest.raises(AppError) as error:
                await sales_api.create_inquiry(other.rooms, data)
            assert error.value.code == sales_api.ERR_SALES_ROLE_CLIENT  # роль — чужой клиент
        own = await sales_api.create_inquiry(other.rooms, rooms_inquiry(20))
    assert own.label == "П-1"  # нумерация своя у каждого отеля
