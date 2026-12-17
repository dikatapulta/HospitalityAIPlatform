"""Запрос: номер, вид по порогу группы, менеджер по группам, видимость по отметке, правка
(spec 0098 §4, §9)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    add_member,
    configure,
    create,
    make_hotel,
    rooms_inquiry,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context


async def test_numbers_are_sequential_and_group_gets_group_manager(hotel: Hotel) -> None:
    first = await create(hotel, rooms_inquiry(20))
    second = await create(hotel, rooms_inquiry(4))
    assert (first.label, second.label) == ("П-1", "П-2")
    assert first.kind is sales_api.InquiryKind.GROUP
    assert first.manager_user_id == hotel.group_manager.user_id
    assert first.next_step is sales_api.MilestoneKey.PRICE_APPROVED
    assert not first.transfer_suggested
    assert second.kind is sales_api.InquiryKind.BOOKING
    assert second.manager_user_id is None
    assert second.transfer_suggested
    assert first.editable


async def test_created_event_carries_no_text(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(12))
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            events = list(
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.event_name == "sales_inquiry.created")
                )
            )
    assert len(events) == 1
    assert events[0].payload["inquiry_id"] == str(read.id)
    assert "summary" not in events[0].payload


async def test_events_department_and_agreement_kinds(hotel: Hotel) -> None:
    event = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.PHONE,
            summary="Банкет",
            guests_count=80,
        ),
        hotel.events,
    )
    assert event.kind is sales_api.InquiryKind.EVENT
    assert event.next_step is sales_api.MilestoneKey.OFFER_SENT  # показ зала необязателен
    agreement = await create(hotel, rooms_inquiry(40, kind="agreement"))
    assert agreement.kind is sales_api.InquiryKind.AGREEMENT
    with pytest.raises(ValueError, match="does not handle"):
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.ROOMS,
            kind=sales_api.InquiryKind.EVENT,
            source=sales_api.InquirySource.MAIL,
            summary="x",
        )


async def test_visibility_by_access_mark(hotel: Hotel) -> None:
    rooms = await create(hotel, rooms_inquiry(20))
    event = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.SITE,
            summary="Свадьба",
        ),
        hotel.events,
    )
    with tenant_context(hotel.tenant_id):
        assert [i.id for i in await sales_api.list_inquiries(hotel.rooms)] == [rooms.id]
        assert {i.id for i in await sales_api.list_inquiries(hotel.viewer)} == {rooms.id, event.id}
        viewed = await sales_api.get_inquiry(hotel.viewer, rooms.id)
        assert not viewed.editable
        for actor in (hotel.events, hotel.nobody):
            with pytest.raises(AppError) as error:
                await sales_api.get_inquiry(actor, rooms.id)
            assert error.value.code == sales_api.ERR_SALES_NOT_FOUND
        with pytest.raises(AppError) as error:
            await sales_api.update_inquiry(
                hotel.viewer, rooms.id, sales_api.InquiryUpdate(summary="Правка")
            )
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        with pytest.raises(AppError) as error:
            await sales_api.create_inquiry(hotel.viewer, rooms_inquiry())
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN


async def test_section_switched_off_is_not_found(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, sales_enabled=False)
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await sales_api.list_inquiries(hotel.rooms)
    assert error.value.code == sales_api.ERR_SALES_NOT_FOUND
    assert error.value.status_code == 404


async def test_linked_inquiry_of_other_department_is_a_link_card(hotel: Hotel) -> None:
    event = await create(
        hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.MAIL,
            summary="Форум",
        ),
        hotel.events,
    )
    # «Создать запрос отделу номеров» — из карточки мероприятия (spec 0099 §4).
    rooms = await create(hotel, rooms_inquiry(15, linked_inquiry_id=event.id), hotel.events)
    with tenant_context(hotel.tenant_id):
        assert (await sales_api.get_inquiry(hotel.rooms, rooms.id)).editable
        assert (await sales_api.get_inquiry(hotel.events, event.id)).linked_inquiry_id == rooms.id
        assert [i.id for i in await sales_api.list_inquiries(hotel.events)] == [event.id]
        # Чужой отдел по связи видит карточку связи, а не запрос (spec 0108 §3).
        for call in (
            sales_api.get_inquiry(hotel.events, rooms.id),
            sales_api.list_quotes(hotel.events, rooms.id),
            sales_api.list_payments(hotel.events, rooms.id),
            sales_api.update_inquiry(
                hotel.events, rooms.id, sales_api.InquiryUpdate(summary="Правка")
            ),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == sales_api.ERR_SALES_NOT_FOUND
        with pytest.raises(AppError) as error:
            await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(linked_inquiry_id=rooms.id))
        assert error.value.status_code == 422
        with pytest.raises(AppError) as error:
            await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(linked_inquiry_id=event.id))
        assert error.value.code == sales_api.ERR_SALES_NOT_FOUND  # чужой отдел не правит


async def test_update_rederives_kind_until_first_milestone(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(4))
    with tenant_context(hotel.tenant_id):
        grown = await sales_api.update_inquiry(
            hotel.rooms, read.id, sales_api.InquiryUpdate(rooms_count=25)
        )
        assert grown.kind is sales_api.InquiryKind.GROUP
        await sales_api.mark_milestone(
            hotel.rooms,
            read.id,
            sales_api.MilestoneMark(key=sales_api.MilestoneKey.OPERA_BLOCK, value="GRP1"),
        )
        shrunk = await sales_api.update_inquiry(
            hotel.rooms, read.id, sales_api.InquiryUpdate(rooms_count=3, summary="Меньше")
        )
    assert shrunk.kind is sales_api.InquiryKind.GROUP
    assert (shrunk.rooms_count, shrunk.summary) == (3, "Меньше")


async def test_client_contact_and_manager_checks(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Конференции"),
        )
        other = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.AGENCY, name="Агентство")
        )
        contact = await sales_api.add_contact(
            hotel.rooms, other.id, sales_api.ContactInput(full_name="Контакт Агентства")
        )
        with pytest.raises(AppError) as error:
            await sales_api.create_inquiry(
                hotel.rooms, rooms_inquiry(client_id=client.id, contact_id=contact.id)
            )
        assert error.value.code == sales_api.ERR_SALES_ROLE_CLIENT
        with pytest.raises(AppError) as error:
            await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(client_id=uuid.uuid4()))
        assert error.value.code == sales_api.ERR_SALES_ROLE_CLIENT
        with pytest.raises(AppError) as error:
            await sales_api.create_inquiry(
                hotel.rooms, rooms_inquiry(manager_user_id=hotel.events.user_id)
            )
        assert error.value.status_code == 422
        read = await sales_api.create_inquiry(
            hotel.rooms, rooms_inquiry(client_id=other.id, contact_id=contact.id)
        )
        moved = await sales_api.update_inquiry(
            hotel.rooms, read.id, sales_api.InquiryUpdate(client_id=client.id)
        )
        assert (moved.client_id, moved.contact_id) == (client.id, None)
        assigned = await sales_api.assign_inquiry_manager(
            hotel.rooms_head, read.id, hotel.rooms.user_id
        )
        assert assigned.manager_user_id == hotel.rooms.user_id


async def test_departed_group_manager_is_skipped(canonical_database: None) -> None:
    hotel = await make_hotel("hotel-sales-departed")
    second = await add_member(hotel.tenant_id, ["rooms:member"])
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.events.user_id), str(second.user_id)],
    )
    read = await create(hotel, rooms_inquiry(30))
    assert read.manager_user_id == second.user_id
