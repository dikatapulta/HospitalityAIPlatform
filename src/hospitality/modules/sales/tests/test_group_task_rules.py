"""Задачи по срокам группы и листам без «Принято» (spec 0098 §6, §8, #1654): задача — за рабочий
день до срока, с датой срока в надписи и пуше; сдвиг срока и проигрыш запроса её снимают;
лист — до «Принято» всех служб, новая версия — новая задача; «Что может сорваться» обзора —
сроки на неделю вперёд без сделанных."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    configure,
    create,
    hotel_today,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_task_rules import ALL_DAY, change, open_tasks
from hospitality.shared.db import session_scope
from hospitality.shared.humanize import month_day_ru
from hospitality.shared.tenancy import tenant_context

Rule = sales_api.TaskRule
ROOMS = sales_api.SalesDepartment.ROOMS
Deadlines = sales_api.GroupDeadlinesWrite


async def _setup(hotel: Hotel, **sales: Any) -> None:
    """Рабочее время круглые сутки: «за рабочий день до срока» — вчера-сегодня, без часа прогона."""
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.group_manager.user_id)],
        working_hours=ALL_DAY,
        **sales,
    )


async def _task(hotel: Hotel, rule: sales_api.TaskRule) -> SalesTask:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(
                select(SalesTask).where(SalesTask.rule == rule).order_by(SalesTask.created_at)
            )
            return list(rows)[-1]


def _buckets(items: list[sales_api.Bucket]) -> list[tuple[str | None, int]]:
    return [(b.key, b.count) for b in items]


async def test_deadline_task_the_day_before_moves_and_leaves(hotel: Hotel) -> None:
    await _setup(hotel)
    today = hotel_today()
    tomorrow = today + timedelta(days=1)
    manager = hotel.group_manager.user_id
    group = await create(hotel, rooms_inquiry(20))  # список гостей по правилу — через 27 дней
    with tenant_context(hotel.tenant_id):
        await sales_api.record_first_reply(hotel.group_manager, group.id)
        await sales_api.set_group_deadlines(
            hotel.rooms,
            group.id,
            Deadlines(hold=tomorrow, prepayment=today + timedelta(days=5)),
        )
    assert await sales_api.run_task_rules() == 1  # предоплата через 5 дней — рано
    assert await sales_api.run_task_rules() == 0  # повтор прохода (P-8)
    assert await open_tasks(hotel) == {(Rule.GROUP_HOLD, group.id, manager)}
    hold = await _task(hotel, Rule.GROUP_HOLD)
    label = f"Придержка номеров группы до {month_day_ru(tomorrow)}"
    with tenant_context(hotel.tenant_id):
        mine = await sales_api.list_my_tasks(hotel.group_manager)
        pushes = await sales_api.tasks_to_push()
        before = await sales_api.department_overview(hotel.rooms_head, ROOMS, today)
        await sales_api.complete_task(hotel.group_manager, hold.id)
        after = await sales_api.department_overview(hotel.rooms_head, ROOMS, today)
    assert [task.label for task in mine.overdue + mine.today] == [label]
    assert [(p.body, p.user_ids) for p in pushes] == [
        (f"Срок: {label} · П-{group.number}", frozenset({manager}))
    ]
    assert _buckets(before.group_deadlines) == [("group_hold", 1), ("group_prepayment", 1)]
    assert _buckets(before.overdue_tasks) == [("group_hold", 1)]
    # Задача придержки закрыта — срок сделан и в «Что может сорваться» не считается.
    assert _buckets(after.group_deadlines) == [("group_prepayment", 1)]
    assert after.overdue_tasks == []

    with tenant_context(hotel.tenant_id):
        await sales_api.set_group_deadlines(
            hotel.rooms, group.id, Deadlines(hold=tomorrow, prepayment=tomorrow)
        )
    assert await sales_api.run_task_rules() == 1
    assert await open_tasks(hotel) == {(Rule.GROUP_PREPAYMENT, group.id, manager)}
    # Срок сдвинули — задача к прежней дате уходит сама, к новой встанет за день до неё.
    with tenant_context(hotel.tenant_id):
        await sales_api.set_group_deadlines(
            hotel.rooms, group.id, Deadlines(hold=tomorrow, prepayment=today + timedelta(days=4))
        )
    assert await sales_api.run_task_rules() == 0
    assert await open_tasks(hotel) == set()
    moved = await _task(hotel, Rule.GROUP_PREPAYMENT)
    assert moved.done_at is not None and moved.done_by_user_id is None
    # Срок вернули на прежнюю дату — та же задача открыта снова, второй нет (#1666).
    with tenant_context(hotel.tenant_id):
        await sales_api.set_group_deadlines(
            hotel.rooms, group.id, Deadlines(hold=tomorrow, prepayment=tomorrow)
        )
    assert await sales_api.run_task_rules() == 1
    assert await open_tasks(hotel) == {(Rule.GROUP_PREPAYMENT, group.id, manager)}
    assert (await _task(hotel, Rule.GROUP_PREPAYMENT)).id == moved.id
    assert await sales_api.run_task_rules() == 0  # повтор прохода (P-8)
    with tenant_context(hotel.tenant_id):
        await sales_api.complete_task(hotel.group_manager, moved.id)
    assert await sales_api.run_task_rules() == 0  # закрытую человеком не открываем
    assert await open_tasks(hotel) == set()

    with tenant_context(hotel.tenant_id):
        await sales_api.set_group_deadlines(
            hotel.rooms, group.id, Deadlines(hold=tomorrow, final_list=tomorrow)
        )
    assert await sales_api.run_task_rules() == 1
    assert await open_tasks(hotel) == {(Rule.GROUP_FINAL_LIST, group.id, manager)}
    await change(
        hotel, SalesInquiry, group.id, status=sales_api.InquiryStatus.LOST, lost_reason="price"
    )
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == set()


async def test_past_deadline_gives_no_task(hotel: Hotel) -> None:
    """Группа заводится за два дня до заезда: срок списка по правилу (3 дня) уже прошёл —
    напоминать поздно, задачи нет."""
    await _setup(hotel)
    group = await create(hotel, rooms_inquiry(20, days_ahead=2))
    with tenant_context(hotel.tenant_id):
        await sales_api.record_first_reply(hotel.group_manager, group.id)
    assert await sales_api.run_task_rules() == 0
    assert await open_tasks(hotel) == set()


async def test_sheet_without_ack_until_every_service_accepts(hotel: Hotel) -> None:
    await _setup(hotel, group_sheet_services=["reception", "kitchen"], sheet_ack_hours=24)
    manager = hotel.group_manager.user_id
    group = await create(hotel, rooms_inquiry(20, days_ahead=1, guests_count=40))
    later = await create(hotel, rooms_inquiry(20, days_ahead=20, guests_count=40))
    with tenant_context(hotel.tenant_id):
        for inquiry in (group, later):
            await sales_api.record_first_reply(hotel.group_manager, inquiry.id)
            await sales_api.send_sheet(hotel.rooms, inquiry.id, sales_api.SheetInput())
        first = (await sales_api.list_sheets(hotel.rooms, group.id))[0]
    assert await sales_api.run_task_rules() == 1  # лист через 20 дней — вне окна
    assert await open_tasks(hotel) == {(Rule.SHEET_UNACKED, group.id, manager)}
    with tenant_context(hotel.tenant_id):
        pushes = await sales_api.tasks_to_push()
        await sales_api.ack_sheet(hotel.rooms.user_id, {"reception"}, first.id)
    assert [p.body for p in pushes] == [f"Срок: Службы не приняли лист заезда · П-{group.number}"]
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == {(Rule.SHEET_UNACKED, group.id, manager)}  # кухня не приняла

    with tenant_context(hotel.tenant_id):
        second = await sales_api.send_sheet(
            hotel.rooms, group.id, sales_api.SheetInput(meals="Завтраки")
        )
    assert await sales_api.run_task_rules() == 1  # новая версия — новый круг «Принято»
    task = await _task(hotel, Rule.SHEET_UNACKED)
    assert task.rule_key is not None and task.rule_key.endswith(str(second.id))
    assert await open_tasks(hotel) == {(Rule.SHEET_UNACKED, group.id, manager)}
    with tenant_context(hotel.tenant_id):
        await sales_api.ack_sheet(hotel.rooms.user_id, {"reception", "kitchen"}, second.id)
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == set()


async def test_group_task_without_manager_goes_to_the_head(hotel: Hotel) -> None:
    await _setup(hotel)
    tomorrow = hotel_today() + timedelta(days=1)
    group = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        await sales_api.record_first_reply(hotel.group_manager, group.id)
        await sales_api.set_group_deadlines(hotel.rooms, group.id, Deadlines(hold=tomorrow))
    await change(hotel, SalesInquiry, group.id, manager_user_id=None)
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == {(Rule.GROUP_HOLD, group.id, None)}
