"""Записи «потом» ревью PR #1624, закрытые до маршрутов кабинета (#1513): действие заместителя
пишется в лог «за кого» (spec 0108 §4), две одновременные первые записи идут по одной (P-8)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from structlog.testing import capture_logs

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    create,
    hotel_today,
    rooms_inquiry,
    staff_context,
)
from hospitality.shared.tenancy import tenant_context

P = sales_api.SalesPermission
ROOMS = sales_api.SalesDepartment.ROOMS


async def test_deputy_actions_are_logged_on_behalf_of_the_absent(hotel: Hotel) -> None:
    """Сотрудник залов замещает сотрудника номеров: правка, статус, «Оставить», клиент."""
    inquiry = await create(hotel, rooms_inquiry(4))
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        await sales_api.set_substitution(
            hotel.rooms_head,
            sales_api.SubstitutionCreate(
                absent_user_id=hotel.rooms.user_id,
                deputy_user_id=hotel.events.user_id,
                department=ROOMS,
                starts_on=today,
                ends_on=today + timedelta(days=3),
                permissions=frozenset({P.WORK}),
            ),
        )
        deputy = await sales_api.load_sales_actor(staff_context(hotel, hotel.events))
        with capture_logs() as logs:
            await sales_api.update_inquiry(
                deputy, inquiry.id, sales_api.InquiryUpdate(summary="Совещание")
            )
            await sales_api.change_inquiry_status(
                deputy, inquiry.id, sales_api.StatusChange(status=sales_api.InquiryStatus.IN_WORK)
            )
            await sales_api.keep_in_sales(deputy, inquiry.id)
            created = await sales_api.create_inquiry(deputy, rooms_inquiry(2))
            await sales_api.create_client(
                deputy, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО «А»")
            )
    absent = str(hotel.rooms.user_id)
    by_event = {entry["event"]: entry for entry in logs}
    for event in (
        "sales.inquiry_updated",
        "sales.inquiry_status_changed",
        "sales.inquiry_kept_in_sales",
        "sales.inquiry_created",
    ):
        assert by_event[event]["on_behalf_of_user_id"] == absent, event
    # Клиенты общие: в своём отделе залов у заместителя `work` своё — за себя.
    assert by_event["sales.client_created"]["on_behalf_of_user_id"] is None
    assert created.department is ROOMS


async def test_first_writes_at_once_do_not_fail(hotel: Hotel) -> None:
    """Два первых «Проверено в PMS» и две передачи одного запроса одновременно: одна отметка,
    одна строка журнала передач; второй — повтор без изменений или 002, а не 500."""
    inquiry = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        checks = await asyncio.gather(
            sales_api.mark_availability_checked(hotel.rooms, inquiry.id),
            sales_api.mark_availability_checked(hotel.rooms, inquiry.id),
        )
        assert all(read.availability_check is not None for read in checks)
        client = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО «Б»")
        )
        requisites = sales_api.RequisitesInput(
            legal_address="Алматы", iik="KZ000000000000000001", bik="ABCDKZKA", bank_name="Банк"
        )
        saved = await asyncio.gather(
            sales_api.set_client_requisites(hotel.rooms, client.id, requisites),
            sales_api.set_client_requisites(hotel.rooms, client.id, requisites),
        )
        assert saved[0].iik == saved[1].iik
        results = await asyncio.gather(
            sales_api.assign_inquiry_manager(hotel.rooms_head, inquiry.id, hotel.rooms.user_id),
            sales_api.assign_inquiry_manager(hotel.rooms_head, inquiry.id, hotel.rooms.user_id),
            return_exceptions=True,
        )
        assert not [r for r in results if not isinstance(r, sales_api.InquiryRead)]
        handovers = await sales_api.list_handovers(hotel.rooms_head, inquiry.id)
    assert len([h for h in handovers if h.to_user_id == hotel.rooms.user_id]) == 1
