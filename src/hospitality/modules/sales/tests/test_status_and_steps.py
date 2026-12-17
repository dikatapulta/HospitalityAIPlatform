"""Таблица переходов статуса и отметки шагов по виду запроса (spec 0098 §4, §5, §11)."""

from __future__ import annotations

import itertools
import uuid

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import Hotel, configure, create, rooms_inquiry
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Status = sales_api.InquiryStatus
Key = sales_api.MilestoneKey

ALLOWED = {
    (Status.NEW, Status.IN_WORK),
    (Status.NEW, Status.LOST),
    (Status.IN_WORK, Status.WAITING_CLIENT),
    (Status.IN_WORK, Status.CONFIRMED),
    (Status.IN_WORK, Status.LOST),
    (Status.WAITING_CLIENT, Status.IN_WORK),
    (Status.WAITING_CLIENT, Status.CONFIRMED),
    (Status.WAITING_CLIENT, Status.LOST),
    (Status.CONFIRMED, Status.CLOSED),
    (Status.CONFIRMED, Status.LOST),
}


def test_transition_table_is_the_spec() -> None:
    table = {
        (current, wanted)
        for current, targets in sales_api.STATUS_TRANSITIONS.items()
        for wanted in targets
    }
    assert table == ALLOWED
    # `transferred` ставит только передача в бронирование, сменой статуса — никогда.
    assert all(wanted is not Status.TRANSFERRED for _, wanted in table)


def test_steps_by_kind_and_next_step() -> None:
    assert sales_api.STEPS_BY_KIND[sales_api.InquiryKind.BOOKING] == (
        Key.CONFIRMATION_SENT,
        Key.OPERA_BOOKING,
        Key.INVOICE_ISSUED,
        Key.PAYMENT_RECEIVED,
        Key.SETTLED,
    )
    assert sales_api.STEPS_BY_KIND[sales_api.InquiryKind.AGREEMENT] == (
        Key.OFFER_SENT,
        Key.CONTRACT_SIGNED,
    )
    group = sales_api.STEPS_BY_KIND[sales_api.InquiryKind.GROUP]
    assert (group[0], group[-1], len(group)) == (Key.PRICE_APPROVED, Key.SETTLED, 10)
    assert len(sales_api.STEPS_BY_KIND[sales_api.InquiryKind.EVENT]) == 10
    assert sales_api.next_step(sales_api.InquiryKind.GROUP, {"price_approved"}) is Key.OFFER_SENT
    assert sales_api.next_step(sales_api.InquiryKind.AGREEMENT, set(Key)) is None
    assert all(key in sales_api.MILESTONE_LABELS for key in Key)


async def _to(
    hotel: Hotel, inquiry_id: uuid.UUID, status: Status, reason: str | None = None
) -> None:
    await sales_api.change_inquiry_status(
        hotel.rooms,
        inquiry_id,
        sales_api.StatusChange(status=status, lost_reason=reason),
    )


@pytest.mark.parametrize(
    ("current", "wanted"),
    [
        pair
        for pair in itertools.product([Status.NEW, Status.IN_WORK, Status.CONFIRMED], list(Status))
        if pair not in ALLOWED and pair[0] is not pair[1] and pair[1] is not Status.LOST
    ],
)
async def test_forbidden_transitions_answer_002(
    hotel: Hotel, current: Status, wanted: Status
) -> None:
    read = await create(hotel, rooms_inquiry())
    with tenant_context(hotel.tenant_id):
        path = {Status.NEW: [], Status.IN_WORK: [Status.IN_WORK]}.get(
            current, [Status.IN_WORK, Status.CONFIRMED]
        )
        for step in path:
            await _to(hotel, read.id, step)
        with pytest.raises(AppError) as error:
            await _to(hotel, read.id, wanted)
    assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION


async def test_lifecycle_timestamps_and_repeat(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry())
    with tenant_context(hotel.tenant_id):
        await _to(hotel, read.id, Status.IN_WORK)
        await _to(hotel, read.id, Status.WAITING_CLIENT)
        await _to(hotel, read.id, Status.IN_WORK)
        await _to(hotel, read.id, Status.CONFIRMED)
        await _to(hotel, read.id, Status.CONFIRMED)  # повтор — без изменений
        confirmed = await sales_api.get_inquiry(hotel.rooms, read.id)
        assert confirmed.confirmed_at is not None and confirmed.closed_at is None
        await _to(hotel, read.id, Status.CLOSED)
        closed = await sales_api.get_inquiry(hotel.rooms, read.id)
        assert closed.closed_at is not None
        with pytest.raises(AppError) as error:
            await sales_api.update_inquiry(
                hotel.rooms, read.id, sales_api.InquiryUpdate(summary="Поздно")
            )
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION


async def test_lost_reason_rules(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry())
    with pytest.raises(ValueError, match="lost_reason"):
        sales_api.StatusChange(status=Status.LOST)
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await _to(hotel, read.id, Status.LOST, "weather")
        assert error.value.code == sales_api.ERR_SALES_SETTING_MISSING
        with pytest.raises(AppError) as error:
            await _to(hotel, read.id, Status.LOST, "same_group")
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        await _to(hotel, read.id, Status.LOST, "price")
        lost = await sales_api.get_inquiry(hotel.rooms, read.id)
    assert (lost.status, lost.lost_reason) == (Status.LOST, "price")
    assert sales_api.counts_as_loss(lost.status, lost.lost_reason)


async def test_milestones_by_kind_and_value(hotel: Hotel) -> None:
    booking = await create(hotel, rooms_inquiry(3))
    with pytest.raises(ValueError, match="needs a value"):
        sales_api.MilestoneMark(key=Key.OPERA_BOOKING)
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await sales_api.mark_milestone(
                hotel.rooms, booking.id, sales_api.MilestoneMark(key=Key.PRICE_APPROVED)
            )
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        mark = sales_api.MilestoneMark(key=Key.OPERA_BOOKING, value="123456")
        await sales_api.mark_milestone(hotel.rooms, booking.id, mark)
        again = await sales_api.mark_milestone(
            hotel.rooms, booking.id, sales_api.MilestoneMark(key=Key.OPERA_BOOKING, value="999")
        )
        assert [(m.key, m.value) for m in again.milestones] == [(Key.OPERA_BOOKING, "123456")]
        assert again.next_step is Key.CONFIRMATION_SENT  # порядок не навязывается
        cleared = await sales_api.unmark_milestone(hotel.rooms, booking.id, Key.OPERA_BOOKING)
        assert cleared.milestones == []
        assert (
            await sales_api.unmark_milestone(hotel.rooms, booking.id, Key.SETTLED)
        ).milestones == []


async def test_group_offer_needs_head_approved_price(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(30))
    offer = sales_api.MilestoneMark(key=Key.OFFER_SENT)
    approve = sales_api.MilestoneMark(key=Key.PRICE_APPROVED)
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await sales_api.mark_milestone(hotel.rooms, group.id, offer)
        assert error.value.code == sales_api.ERR_SALES_PRICE_NOT_APPROVED
        with pytest.raises(AppError) as error:
            await sales_api.mark_milestone(hotel.rooms, group.id, approve)
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        await sales_api.mark_milestone(hotel.rooms_head, group.id, approve)
        with pytest.raises(AppError) as error:
            await sales_api.unmark_milestone(hotel.rooms, group.id, Key.PRICE_APPROVED)
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        read = await sales_api.mark_milestone(hotel.rooms, group.id, offer)
    assert read.next_step is Key.OPERA_BLOCK
    assert [m.label for m in read.milestones] == ["Цена утверждена", "Предложение отправлено"]


async def test_offer_without_approval_when_hotel_allows(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, group_price_needs_approval=False)
    group = await create(hotel, rooms_inquiry(30))
    with tenant_context(hotel.tenant_id):
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        read = await sales_api.mark_milestone(
            hotel.rooms, group.id, sales_api.MilestoneMark(key=Key.OFFER_SENT)
        )
    assert read.next_step is Key.PRICE_APPROVED
