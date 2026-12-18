"""Задачи и планы в сроках хранения и «Стереть данные человека» (#1514, spec 0108 §5): закрытая
задача и старый план удаляются, текст задачи уходит с лентой запроса, с клиентом и по имени."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.task_models import SalesTarget, SalesTask
from hospitality.modules.sales.tests.conftest import Hotel, create, hotel_today, rooms_inquiry
from hospitality.modules.sales.tests.test_erasure import _client
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context

ROOMS = sales_api.SalesDepartment.ROOMS
LOST = sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="other")


async def _task(hotel: Hotel, text: str, **fields: Any) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        created = await sales_api.create_task(
            hotel.rooms_head,
            sales_api.TaskCreate.model_validate(
                {"text": text, "due_on": hotel_today() + timedelta(days=1), **fields}
            ),
        )
    return created.id


async def _set(hotel: Hotel, model: Any, where: Any, **values: Any) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(model).where(where).values(**values))


async def _texts(hotel: Hotel) -> dict[uuid.UUID, str | None]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(select(SalesTask.id, SalesTask.text))
            return {row.id: row.text for row in rows}


async def test_done_tasks_and_old_plans_go_by_their_terms(hotel: Hotel) -> None:
    lost = await create(hotel, rooms_inquiry())
    on_lost = await _task(hotel, "Отправить Ивановой меню", inquiry_id=lost.id)
    old_done = await _task(hotel, "Сверить счёт")
    fresh_done = await _task(hotel, "Сверить акт")
    still_open = await _task(hotel, "Позвонить в агентство")
    month = hotel_today().replace(day=1)
    with tenant_context(hotel.tenant_id):
        await sales_api.complete_task(hotel.rooms_head, old_done)
        await sales_api.complete_task(hotel.rooms_head, fresh_done)
        await sales_api.change_inquiry_status(hotel.rooms_head, lost.id, LOST)
        for user in (hotel.rooms, hotel.group_manager):
            await sales_api.set_target(
                hotel.rooms_head,
                sales_api.TargetSet(
                    user_id=user.user_id, department=ROOMS, month=month, amount=Decimal(1_000)
                ),
            )
    now = utc_now()
    await _set(hotel, SalesTask, SalesTask.id == old_done, done_at=now - timedelta(days=366))
    await _set(hotel, SalesInquiry, SalesInquiry.id == lost.id, closed_at=now - timedelta(days=366))
    old_month = (now - timedelta(days=1095 + 40)).date().replace(day=1)
    await _set(hotel, SalesTarget, SalesTarget.user_id == hotel.rooms.user_id, month=old_month)

    with tenant_context(hotel.tenant_id):
        first = await sales_api.enforce_sales_retention(utc_now())
        second = await sales_api.enforce_sales_retention(utc_now())

    assert (first.tasks_deleted, first.targets_deleted, first.inquiries_anonymized) == (1, 1, 1)
    assert (second.tasks_deleted, second.targets_deleted) == (0, 0)
    texts = await _texts(hotel)
    assert old_done not in texts
    assert texts[on_lost] == sales_api.SCRUBBED_SUMMARY
    assert texts[fresh_done] == "Сверить акт" and texts[still_open] == "Позвонить в агентство"
    with tenant_context(hotel.tenant_id):
        assert await sales_api.list_targets(hotel.rooms_head, ROOMS, month) == {
            hotel.group_manager.user_id: Decimal(1_000)
        }


async def test_erase_person_scrubs_task_texts_not_only_answers(hotel: Hotel) -> None:
    person = await _client(hotel, "private", "Иван Петров", "ivan@example.kz", "+77015551122")
    own = await create(hotel, rooms_inquiry(client_id=person))
    of_client = await _task(hotel, "Перезвонить по договору", client_id=person)
    of_inquiry = await _task(hotel, "Уточнить меню", inquiry_id=own.id)
    named = await _task(hotel, "Позвонить: Иван  Петров, 8 701 555 11 22")
    other = await _task(hotel, "Заказать цветы в холл")
    query = sales_api.PersonQuery(phone="87015551122")

    with tenant_context(hotel.tenant_id):
        found = await sales_api.find_person(query)
        assert [item.id for item in found.tasks] == [named]
        by_name = await sales_api.find_person(sales_api.PersonQuery(name="иван петров"))
        assert [item.id for item in by_name.tasks] == [named]
        done = await sales_api.erase_person(query, confirm=found.total)
        assert done.tasks_scrubbed == 3
        again = await sales_api.find_person(query)
        assert again.total == 0

    texts = await _texts(hotel)
    assert {texts[of_client], texts[of_inquiry], texts[named]} == {sales_api.SCRUBBED_SUMMARY}
    assert texts[other] == "Заказать цветы в холл"
