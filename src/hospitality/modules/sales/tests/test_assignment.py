"""Ответственный: «Без ответственного», «Взять себе», «Назначить», «Передать…» (spec 0098 §4,
§11)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesHandover
from hospitality.modules.sales.tests.conftest import Hotel, create, rooms_inquiry
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

NOTE = "Клиент просит звонить после обеда"


async def test_unassigned_queue_oldest_first_with_age(hotel: Hotel) -> None:
    older = await create(hotel, rooms_inquiry(4, received_at=utc_now() - timedelta(hours=3)))
    newer = await create(hotel, rooms_inquiry(5))
    await create(hotel, rooms_inquiry(30))  # группа сразу получает менеджера по группам
    with tenant_context(hotel.tenant_id):
        queue = await sales_api.list_unassigned(hotel.rooms)
        assert [item.inquiry.id for item in queue] == [older.id, newer.id]
        assert queue[0].waiting_seconds >= 3 * 3600
        assert await sales_api.list_unassigned(hotel.events) == []
        assert len(await sales_api.list_unassigned(hotel.viewer)) == 2
        await sales_api.take_inquiry(hotel.rooms, older.id)
        assert [i.inquiry.id for i in await sales_api.list_unassigned(hotel.rooms)] == [newer.id]


async def test_take_assign_and_hand_over(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(4))
    with tenant_context(hotel.tenant_id):
        taken = await sales_api.take_inquiry(hotel.rooms, read.id)
        assert taken.manager_user_id == hotel.rooms.user_id
        assert (await sales_api.take_inquiry(hotel.rooms, read.id)).manager_user_id  # повтор
        # Взятый чужой запрос себе не забрать и не передать — это «Назначить» руководителя.
        for call in (
            sales_api.take_inquiry(hotel.group_manager, read.id),
            sales_api.assign_inquiry_manager(hotel.group_manager, read.id, None),
            sales_api.take_inquiry(hotel.viewer, read.id),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        # Своё менеджер передаёт сам — с заметкой преемнику; сотруднику другого отдела — нет.
        with pytest.raises(AppError) as error:
            await sales_api.assign_inquiry_manager(hotel.rooms, read.id, hotel.events.user_id)
        assert error.value.status_code == 422
        passed = await sales_api.assign_inquiry_manager(
            hotel.rooms, read.id, hotel.group_manager.user_id, note=f"  {NOTE}  "
        )
        assert passed.manager_user_id == hotel.group_manager.user_id
        # Руководитель назначает кого угодно из отдела и снимает в «Без ответственного».
        await sales_api.assign_inquiry_manager(hotel.rooms_head, read.id, hotel.rooms.user_id)
        await sales_api.assign_inquiry_manager(hotel.rooms_head, read.id, None)
        handovers = await sales_api.list_handovers(hotel.rooms, read.id)
        seen_by_viewer = await sales_api.list_handovers(hotel.viewer, read.id)
        async with session_scope() as session:
            stored = await session.scalar(
                select(SalesHandover.note_ciphertext).where(
                    SalesHandover.note_ciphertext.is_not(None)
                )
            )
    assert [(h.from_user_id, h.to_user_id) for h in handovers] == [
        (None, hotel.rooms.user_id),
        (hotel.rooms.user_id, hotel.group_manager.user_id),
        (hotel.group_manager.user_id, hotel.rooms.user_id),
        (hotel.rooms.user_id, None),
    ]
    assert [h.note for h in handovers] == [None, NOTE, None, None]
    assert handovers[2].by_user_id == hotel.rooms_head.user_id
    assert [h.note for h in seen_by_viewer] == [None] * 4  # заметку видит только ведущий отдел
    assert stored is not None and NOTE.encode() not in stored


async def test_closed_inquiry_keeps_its_manager(hotel: Hotel) -> None:
    read = await create(hotel, rooms_inquiry(4))
    with tenant_context(hotel.tenant_id):
        await sales_api.change_inquiry_status(
            hotel.rooms,
            read.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="other"),
        )
        with pytest.raises(AppError) as error:
            await sales_api.take_inquiry(hotel.rooms, read.id)
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        assert await sales_api.list_unassigned(hotel.rooms) == []
