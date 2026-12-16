"""Порог группы и передача в бронирование, «одна группа — несколько заказчиков» (spec 0098 §4)."""

from __future__ import annotations

from datetime import date

import pytest

from hospitality.modules.requests import api as requests_api
from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales import grouping
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.tests.conftest import Hotel, configure, create, rooms_inquiry
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Status = sales_api.InquiryStatus


async def _booking_service(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reservations", name="Бронирование")
        )
    await configure(hotel.tenant_id, booking_category_key="reservations")


async def test_transfer_creates_one_request_without_contacts(hotel: Hotel) -> None:
    await _booking_service(hotel)
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.PRIVATE, name="Айгерим Частная"),
        )
    read = await create(hotel, rooms_inquiry(4, client_id=client.id))
    assert read.transfer_suggested
    with tenant_context(hotel.tenant_id):
        moved = await sales_api.transfer_to_booking(hotel.rooms, read.id)
        again = await sales_api.transfer_to_booking(hotel.rooms, read.id)
        assert moved.booking_request_id is not None
        requests = await requests_api.list_requests_by_ids([moved.booking_request_id])
    assert (moved.status, again.booking_request_id) == (
        Status.TRANSFERRED,
        moved.booking_request_id,
    )
    assert moved.closed_at is not None and not moved.transfer_suggested
    [request] = requests
    assert request.id == moved.booking_request_id
    assert request.summary.startswith("Запрос П-1 из отдела продаж, номеров: 4")
    assert "Айгерим" not in request.summary


async def test_transfer_retry_after_failure_keeps_one_request(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Заявка создана, а статус не записан (сбой) — повтор не плодит вторую заявку службе."""
    await _booking_service(hotel)
    read = await create(hotel, rooms_inquiry(4))

    async def _fail(*_: object, **__: object) -> None:
        raise RuntimeError("crash after the request was created")

    with tenant_context(hotel.tenant_id):
        monkeypatch.setattr(grouping, "publish", _fail)
        with pytest.raises(RuntimeError):
            await sales_api.transfer_to_booking(hotel.rooms, read.id)
        assert (await sales_api.get_inquiry(hotel.rooms, read.id)).status is Status.NEW
        monkeypatch.undo()
        moved = await sales_api.transfer_to_booking(hotel.rooms, read.id)
        page = await requests_api.list_requests(limit=10, offset=0)
    assert moved.status is Status.TRANSFERRED
    assert [r.id for r in page.items] == [moved.booking_request_id]


async def test_transfer_rules(hotel: Hotel) -> None:
    booking = await create(hotel, rooms_inquiry(4))
    group = await create(hotel, rooms_inquiry(30))
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as error:
            await sales_api.transfer_to_booking(hotel.rooms, booking.id)
        assert error.value.code == sales_api.ERR_SALES_SETTING_MISSING
        await configure(hotel.tenant_id, booking_category_key="reservations")
        with pytest.raises(AppError) as error:
            await sales_api.transfer_to_booking(hotel.rooms, booking.id)
        assert error.value.code == sales_api.ERR_SALES_SETTING_MISSING  # службы нет
        with pytest.raises(AppError) as error:
            await sales_api.transfer_to_booking(hotel.rooms, group.id)
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        kept = await sales_api.keep_in_sales(hotel.rooms, booking.id)
        assert kept.kept_in_sales and not kept.transfer_suggested
        assert (await sales_api.keep_in_sales(hotel.rooms, booking.id)).kept_in_sales


async def test_similar_inquiries_and_one_group(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        agents = [
            await sales_api.create_client(
                hotel.rooms,
                sales_api.ClientCreate(kind=sales_api.ClientKind.AGENCY, name=f"Агент {n}"),
            )
            for n in range(3)
        ]
    first = await create(hotel, rooms_inquiry(20, client_id=agents[0].id))
    near = await create(hotel, rooms_inquiry(23, days_ahead=31, client_id=agents[1].id))
    far = await create(hotel, rooms_inquiry(20, days_ahead=33, client_id=agents[2].id))
    bigger = await create(hotel, rooms_inquiry(30, client_id=agents[2].id))
    same_client = await create(hotel, rooms_inquiry(20, client_id=agents[0].id))
    other = await create(hotel, rooms_inquiry(19, days_ahead=29, client_id=agents[2].id))
    with tenant_context(hotel.tenant_id):
        similar = await sales_api.find_similar_inquiries(hotel.rooms, first.id)
        # Не похожи: заезд через 3 дня (far), +50 % номеров (bigger), тот же клиент (same_client).
        assert {i.id for i in similar} == {near.id, other.id}
        assert not {far.id, bigger.id, same_client.id} & {i.id for i in similar}
        await sales_api.mark_different_groups(hotel.rooms, first.id, other.id)
        group = await sales_api.link_same_group(hotel.rooms, first.id, near.id)
        assert {i.id for i in group} == {first.id, near.id}
        assert await sales_api.find_similar_inquiries(hotel.rooms, first.id) == []
        for status in (Status.IN_WORK, Status.CONFIRMED):
            await sales_api.change_inquiry_status(
                hotel.rooms, near.id, sales_api.StatusChange(status=status)
            )
        members = await sales_api.list_same_group(hotel.rooms, first.id)
        [loser] = sales_api.same_group_losses(members)
        assert loser.id == first.id
        lost = await sales_api.change_inquiry_status(
            hotel.rooms,
            first.id,
            sales_api.StatusChange(status=Status.LOST, lost_reason="same_group"),
        )
    assert not sales_api.counts_as_loss(lost.status, lost.lost_reason)
    assert sales_api.same_group_losses([lost]) == []


async def test_one_group_merges_existing_groups(hotel: Hotel) -> None:
    reads = [await create(hotel, rooms_inquiry(20 + n)) for n in range(4)]
    with tenant_context(hotel.tenant_id):
        await sales_api.link_same_group(hotel.rooms, reads[0].id, reads[1].id)
        await sales_api.link_same_group(hotel.rooms, reads[2].id, reads[3].id)
        merged = await sales_api.link_same_group(hotel.rooms, reads[1].id, reads[2].id)
        assert {i.id for i in merged} == {r.id for r in reads}
        assert len({i.same_group_id for i in merged}) == 1
        with pytest.raises(AppError) as error:
            await sales_api.link_same_group(hotel.rooms, reads[0].id, reads[0].id)
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        alone = await create(hotel, rooms_inquiry(5, days_ahead=90))
        assert [i.id for i in await sales_api.list_same_group(hotel.rooms, alone.id)] == [alone.id]


def test_transfer_summary_and_loss_share() -> None:
    bare = SalesInquiry(number=7, rooms_count=None, check_in=None, check_out=None)
    assert sales_api.transfer_summary(bare) == "Запрос П-7 из отдела продаж"
    dated = SalesInquiry(
        number=8, rooms_count=3, check_in=date(2027, 3, 30), check_out=date(2027, 4, 2)
    )
    assert sales_api.transfer_summary(dated) == (
        "Запрос П-8 из отдела продаж, номеров: 3, 30 марта – 2 апреля"
    )
    assert sales_api.counts_as_loss(Status.LOST, "price")
    assert not sales_api.counts_as_loss(Status.CLOSED, None)
