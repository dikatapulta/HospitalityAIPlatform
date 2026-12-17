"""«Передать дела», проход «ничьих» дел и журнал выгрузок (spec 0108 §3–§4)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.tests.conftest import Hotel, add_member, create, rooms_inquiry
from hospitality.platform.models import StaffAction, StaffActionLog
from hospitality.platform.sales_access import SalesAccess
from hospitality.platform.staff_sales_access import set_member_sales_access
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context


async def _assigned(hotel: Hotel, manager: sales_api.SalesActor) -> sales_api.InquiryRead:
    inquiry = await create(hotel, rooms_inquiry(rooms=5))
    with tenant_context(hotel.tenant_id):
        return await sales_api.assign_inquiry_manager(hotel.rooms_head, inquiry.id, manager.user_id)


async def test_handover_moves_open_work_to_one_successor_or_the_queue(hotel: Hotel) -> None:
    leaving = await add_member(hotel.tenant_id, ["rooms:member", "+export_pd"])
    first = await _assigned(hotel, leaving)
    second = await _assigned(hotel, leaving)
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate.model_validate(
                {"kind": "company", "name": "ТОО", "manager_user_id": str(leaving.user_id)}
            ),
        )
        await sales_api.record_export(
            leaving, sales_api.ExportKind.GUESTS, 3, department=sales_api.SalesDepartment.ROOMS
        )
        preview = await sales_api.handover_preview(hotel.rooms_head, leaving.user_id)
        assert {item.id for item in preview.inquiries} == {first.id, second.id}
        assert preview.client_ids == [client.id]
        assert [(item.kind, item.rows_count) for item in preview.exports] == [
            (sales_api.ExportKind.GUESTS, 3)
        ]

        done = await sales_api.handover(
            hotel.rooms_head,
            leaving.user_id,
            sales_api.HandoverPlan(
                successor_user_id=hotel.rooms.user_id,
                items=(sales_api.HandoverItem(inquiry_id=second.id, to_user_id=None),),
                note="Клиент ждёт звонка",
            ),
        )
        assert (done.transferred, done.unassigned, done.clients) == (1, 1, 1)
        assert (await sales_api.get_inquiry(hotel.rooms, first.id)).manager_user_id == (
            hotel.rooms.user_id
        )
        queue = await sales_api.list_unassigned(hotel.rooms_head)
        assert [item.inquiry.id for item in queue] == [second.id]
        handovers = await sales_api.list_handovers(hotel.rooms_head, first.id)
        assert handovers[-1].note == "Клиент ждёт звонка"
        assert handovers[-1].by_user_id == hotel.rooms_head.user_id
        async with session_scope() as session:
            assert (await session.get(SalesClient, client.id)).manager_user_id == (  # type: ignore[union-attr]
                hotel.rooms.user_id
            )
        # Повтор: дел у ушедшего больше нет.
        again = await sales_api.handover(
            hotel.rooms_head, leaving.user_id, sales_api.HandoverPlan()
        )
        assert (again.transferred, again.unassigned, again.clients) == (0, 0, 0)


async def test_handover_needs_assign_and_a_successor_of_the_department(hotel: Hotel) -> None:
    leaving = await add_member(hotel.tenant_id, ["rooms:member"])
    inquiry = await _assigned(hotel, leaving)
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as denied:
            await sales_api.handover_preview(hotel.rooms, leaving.user_id)
        assert denied.value.code == sales_api.ERR_SALES_FORBIDDEN
        with pytest.raises(AppError) as wrong:
            await sales_api.handover(
                hotel.rooms_head,
                leaving.user_id,
                sales_api.HandoverPlan(successor_user_id=hotel.events.user_id),
            )
        assert wrong.value.status_code == 422
        for plan in (
            sales_api.HandoverPlan(successor_user_id=leaving.user_id),
            sales_api.HandoverPlan(
                items=(sales_api.HandoverItem(inquiry_id=uuid.uuid4(), to_user_id=None),)
            ),
        ):
            with pytest.raises(AppError) as refused:
                await sales_api.handover(hotel.rooms_head, leaving.user_id, plan)
            assert refused.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
        assert (await sales_api.get_inquiry(hotel.rooms_head, inquiry.id)).manager_user_id == (
            leaving.user_id
        )


async def test_removed_access_releases_open_work_without_handover(hotel: Hotel) -> None:
    leaving = await add_member(hotel.tenant_id, ["rooms:member", "events:member"])
    staying = await _assigned(hotel, hotel.rooms)
    left = await _assigned(hotel, leaving)
    closed = await _assigned(hotel, leaving)
    with tenant_context(hotel.tenant_id):
        await sales_api.change_inquiry_status(
            leaving,
            closed.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="other"),
        )
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate.model_validate(
                {"kind": "company", "name": "ТОО", "manager_user_id": str(leaving.user_id)}
            ),
        )
    # Перевод в другой отдел: номера сняты, банкеты остались — клиента ведёт по-прежнему.
    await set_member_sales_access(
        leaving.user_id,
        hotel.tenant_id,
        SalesAccess.from_marks(["events:member"]),
        actor_user_id=hotel.rooms_head.user_id,
    )

    assert await sales_api.release_orphaned_work() == 1
    assert await sales_api.release_orphaned_work() == 0  # P-8
    with tenant_context(hotel.tenant_id):
        assert (await sales_api.get_inquiry(hotel.rooms_head, left.id)).manager_user_id is None
        assert (await sales_api.get_inquiry(hotel.rooms_head, closed.id)).manager_user_id == (
            leaving.user_id
        )
        assert (await sales_api.get_inquiry(hotel.rooms_head, staying.id)).manager_user_id == (
            hotel.rooms.user_id
        )
        released = (await sales_api.list_handovers(hotel.rooms_head, left.id))[-1]
        assert (released.from_user_id, released.to_user_id, released.by_user_id) == (
            leaving.user_id,
            None,
            None,
        )
        async with session_scope() as session:
            row = await session.get(SalesClient, client.id)
            assert row is not None and row.manager_user_id == leaving.user_id

    await set_member_sales_access(
        leaving.user_id, hotel.tenant_id, SalesAccess(), actor_user_id=hotel.rooms_head.user_id
    )
    await sales_api.release_orphaned_work()
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            row = await session.get(SalesClient, client.id)
            assert row is not None and row.manager_user_id is None


async def test_export_needs_its_permission_and_leaves_a_journal_row(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        for actor, kind in (
            (hotel.rooms, sales_api.ExportKind.GUESTS),
            (hotel.viewer, sales_api.ExportKind.CLIENTS),
            (hotel.accountant, sales_api.ExportKind.ATTACHMENT),
        ):
            with pytest.raises(AppError) as denied:
                await sales_api.record_export(
                    actor, kind, 10, department=sales_api.SalesDepartment.ROOMS
                )
            assert denied.value.code == sales_api.ERR_SALES_FORBIDDEN

        await sales_api.record_export(
            hotel.rooms_head,
            sales_api.ExportKind.GUESTS,
            42,
            department=sales_api.SalesDepartment.ROOMS,
        )
        await sales_api.record_export(hotel.viewer, sales_api.ExportKind.FINANCE, 7)
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(
                        StaffActionLog.actor_user_id,
                        StaffActionLog.action,
                        StaffActionLog.rows_count,
                    ).order_by(StaffActionLog.occurred_at)
                )
            ).all()
        exports = await sales_api.list_exports(hotel.rooms_head.user_id)
    assert [tuple(row) for row in rows] == [
        (hotel.rooms_head.user_id, StaffAction.SALES_EXPORT_GUESTS, 42),
        (hotel.viewer.user_id, StaffAction.SALES_EXPORT_FINANCE, 7),
    ]
    assert [(item.kind, item.rows_count) for item in exports] == [(sales_api.ExportKind.GUESTS, 42)]


async def test_hotel_manager_hands_over_without_a_sales_mark(hotel: Hotel) -> None:
    leaving = await add_member(hotel.tenant_id, ["rooms:member"])
    inquiry = await _assigned(hotel, leaving)
    manager = sales_api.SalesActor(
        staff=hotel.nobody.staff, access=SalesAccess(), hotel_manager=True
    )
    with tenant_context(hotel.tenant_id):
        done = await sales_api.handover(
            manager, leaving.user_id, sales_api.HandoverPlan(successor_user_id=hotel.rooms.user_id)
        )
        assert done.transferred == 1
        assert (await sales_api.get_inquiry(hotel.rooms, inquiry.id)).manager_user_id == (
            hotel.rooms.user_id
        )
        with pytest.raises(AppError) as hidden:
            await sales_api.handover_preview(hotel.nobody, leaving.user_id)
        assert hidden.value.code == sales_api.ERR_SALES_NOT_FOUND
