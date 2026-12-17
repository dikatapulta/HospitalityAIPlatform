"""«Проверено в PMS», карточка связи, подтверждение оплаты по полномочию, ссылка на строку
витрины (spec 0098 §5, §11; spec 0108 §3; spec 0100 §10)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    add_member,
    configure,
    create,
    hotel_today,
    rooms_inquiry,
)
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Key = sales_api.MilestoneKey
OFFER = sales_api.MilestoneMark(key=Key.OFFER_SENT)


def _line(
    days_ahead: int, *, rooms: int = 20, rate: str | None = None
) -> sales_api.InquiryLineInput:
    check_in = hotel_today() + timedelta(days=days_ahead)
    return sales_api.InquiryLineInput(
        room_type="Standard",
        rooms=rooms,
        check_in=check_in,
        check_out=check_in + timedelta(days=2),
        rate=Decimal(rate) if rate else None,
    )


async def test_group_offer_needs_a_current_pms_check(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, group_price_needs_approval=False)
    group = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await sales_api.mark_milestone(hotel.rooms, group.id, OFFER)
        assert error.value.code == sales_api.ERR_SALES_AVAILABILITY_UNCHECKED
        checked = await sales_api.mark_availability_checked(hotel.rooms, group.id)
        assert checked.availability_check is not None and not checked.availability_stale
        assert checked.availability_check.checked_by_user_id == hotel.rooms.user_id
        # Строки расчёта вместо шапки — другой расчёт: отметка снята.
        await sales_api.set_inquiry_lines(hotel.rooms, group.id, [_line(30)])
        stale = await sales_api.get_inquiry(hotel.rooms, group.id)
        assert stale.availability_check is None and stale.availability_stale
        with pytest.raises(AppError) as error:
            await sales_api.mark_milestone(hotel.rooms, group.id, OFFER)
        assert error.value.code == sales_api.ERR_SALES_AVAILABILITY_UNCHECKED
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        # Тариф наличия не меняет; даты меняют.
        await sales_api.set_inquiry_lines(hotel.rooms, group.id, [_line(30, rate="45000")])
        assert (await sales_api.get_inquiry(hotel.rooms, group.id)).availability_check is not None
        await sales_api.set_inquiry_lines(hotel.rooms, group.id, [_line(31, rate="45000")])
        assert (await sales_api.get_inquiry(hotel.rooms, group.id)).availability_stale
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        read = await sales_api.mark_milestone(hotel.rooms, group.id, OFFER)
    assert Key.OFFER_SENT in {m.key for m in read.milestones}


async def test_header_change_clears_the_check_and_rules(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    agreement = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.ROOMS,
            kind=sales_api.InquiryKind.AGREEMENT,
            source=sales_api.InquirySource.PHONE,
            summary="Условия на год",
        ),
    )
    event = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.MAIL,
            summary="Банкет",
            check_in=hotel_today() + timedelta(days=9),
            check_out=hotel_today() + timedelta(days=10),
            rooms_count=1,
        ),
        hotel.events,
    )
    with tenant_context(hotel.tenant_id):
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        again = await sales_api.mark_availability_checked(hotel.rooms_head, group.id)
        assert again.availability_check is not None  # повтор на тот же расчёт — та же отметка
        assert again.availability_check.checked_by_user_id == hotel.rooms.user_id
        summary = await sales_api.update_inquiry(
            hotel.rooms, group.id, sales_api.InquiryUpdate(summary="Другая суть")
        )
        assert summary.availability_check is not None
        grown = await sales_api.update_inquiry(
            hotel.rooms, group.id, sales_api.InquiryUpdate(rooms_count=25)
        )
        assert grown.availability_stale
        for actor, inquiry_id, code in (
            (hotel.rooms, agreement.id, sales_api.ERR_SALES_INVALID_TRANSITION),
            (hotel.events, event.id, sales_api.ERR_SALES_INVALID_TRANSITION),
            (hotel.viewer, group.id, sales_api.ERR_SALES_FORBIDDEN),
        ):
            with pytest.raises(AppError) as error:
                await sales_api.mark_availability_checked(actor, inquiry_id)
            assert error.value.code == code


async def test_link_card_shows_state_without_money(hotel: Hotel) -> None:
    event = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.MAIL,
            summary="Форум",
        ),
        hotel.events,
    )
    rooms = await create(hotel, rooms_inquiry(15, linked_inquiry_id=event.id), hotel.events)
    lonely = await create(hotel, rooms_inquiry(12))
    with tenant_context(hotel.tenant_id):
        await sales_api.set_inquiry_lines(hotel.rooms, rooms.id, [_line(30, rate="45000")])
        for key, value in ((Key.OPERA_BLOCK, "BLK1"), (Key.CONTRACT_SIGNED, None)):
            await sales_api.mark_milestone(
                hotel.rooms, rooms.id, sales_api.MilestoneMark(key=key, value=value)
            )
        card = await sales_api.get_link_card(hotel.events, rooms.id)
        assert (card.label, card.rooms_count, card.state_steps) == (
            rooms.label,
            15,
            [Key.OPERA_BLOCK],
        )
        assert set(sales_api.LinkCard.model_fields).isdisjoint(
            {"summary", "client_id", "payer_client_id", "total", "lines", "milestones"}
        )
        assert (await sales_api.get_link_card(hotel.rooms, rooms.id)).id == rooms.id
        with pytest.raises(AppError) as error:
            await sales_api.get_link_card(hotel.events, lonely.id)
        assert error.value.code == sales_api.ERR_SALES_NOT_FOUND


async def test_payment_is_confirmed_by_permission(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(4))
    with tenant_context(hotel.tenant_id):
        payments = [
            await sales_api.add_payment(
                hotel.rooms,
                read.id,
                sales_api.PaymentCreate(
                    kind=sales_api.PaymentKind.PREPAYMENT,
                    amount=Decimal("100000"),
                    due_date=hotel_today(),
                ),
            )
            for _ in range(2)
        ]
        # Бухгалтер не ведёт отдел, но подтверждает оплату (spec 0108 §3).
        paid = await sales_api.mark_payment_paid(hotel.accountant, payments[0].id, basis="П/п 1")
        assert paid.paid_by_user_id == hotel.accountant.user_id
        assert [p.id for p in await sales_api.list_payments(hotel.accountant, read.id)] == [
            p.id for p in payments
        ]
        only_accountant = await add_member(hotel.tenant_id, ["rooms:member", "-confirm_payment"])
        for actor in (hotel.viewer, only_accountant):
            with pytest.raises(AppError) as error:
                await sales_api.mark_payment_paid(actor, payments[1].id, basis="П/п 2")
            assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        with pytest.raises(AppError) as error:
            await sales_api.add_payment(
                hotel.accountant,
                read.id,
                sales_api.PaymentCreate(
                    kind=sales_api.PaymentKind.BALANCE, amount=Decimal("1"), due_date=hotel_today()
                ),
            )
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN


async def test_showroom_request_link_is_one_per_row(hotel: Hotel) -> None:
    showroom_request_id = uuid.uuid4()
    read = await create(
        hotel, rooms_inquiry(15, source="site", showroom_request_id=showroom_request_id)
    )
    assert read.showroom_request_id == showroom_request_id
    with pytest.raises(IntegrityError):
        await create(hotel, rooms_inquiry(15, showroom_request_id=showroom_request_id))
