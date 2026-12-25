"""Задачи (spec 0098 §8, #1514): «Поставить задачу» себе и другому, срок в прошлом, «Готово»
и его повтор, «Мои дела» — свои, замещаемого и руководителю отдела, первый ответ."""

from __future__ import annotations

import uuid
from datetime import time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select, update
from structlog.testing import capture_logs

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tests.conftest import (
    TIMEZONE,
    Hotel,
    add_member,
    configure,
    create,
    hotel_today,
    rooms_inquiry,
    staff_context,
)
from hospitality.modules.sales.working_time import day_end
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

P = sales_api.SalesPermission
ROOMS = sales_api.SalesDepartment.ROOMS
TEXT = "Позвонить Ивановой про трансфер"


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


def task(**fields: Any) -> sales_api.TaskCreate:
    return sales_api.TaskCreate.model_validate(
        {"text": TEXT, "due_on": hotel_today() + timedelta(days=1), **fields}
    )


async def set_due(task_id: uuid.UUID, *, overdue: bool) -> None:
    """Срок сегодня: просроченный — минуту назад, иначе — последняя секунда дня отеля."""
    due = (
        utc_now() - timedelta(minutes=1)
        if overdue
        else day_end(hotel_today(), ZoneInfo(TIMEZONE)) - timedelta(seconds=1)
    )
    async with session_scope() as session:
        await session.execute(update(SalesTask).where(SalesTask.id == task_id).values(due_at=due))


async def test_task_for_self_for_other_and_due_in_the_past(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        with capture_logs() as logs:
            mine = await sales_api.create_task(
                hotel.group_manager, task(due_time=time(15, 30), inquiry_id=group.id)
            )
        assert (mine.assignee_user_id, mine.department, mine.inquiry_label) == (
            hotel.group_manager.user_id,
            ROOMS,
            f"П-{group.number}",
        )
        assert mine.label == TEXT and mine.closable and not mine.overdue
        local = mine.due_at.astimezone(ZoneInfo(TIMEZONE))
        assert (local.date(), local.time()) == (hotel_today() + timedelta(days=1), time(15, 30))
        # Без времени — к концу рабочего дня отдела.
        plain = await sales_api.create_task(hotel.rooms, task())
        assert plain.due_at.astimezone(ZoneInfo(TIMEZONE)).time() == time(19, 0)
        # Сегодня без времени — не отказ, даже когда рабочий день кончился.
        today = await sales_api.create_task(hotel.rooms, task(due_on=hotel_today()))
        assert today.due_at >= utc_now() - timedelta(minutes=1)

        other = task(assignee_user_id=hotel.rooms.user_id)
        assert await code(sales_api.create_task(hotel.group_manager, other)) == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        given = await sales_api.create_task(hotel.rooms_head, other)
        assert given.assignee_user_id == hotel.rooms.user_id
        stranger = task(assignee_user_id=hotel.events.user_id)
        with pytest.raises(AppError) as caught:
            await sales_api.create_task(hotel.rooms_head, stranger)
        assert caught.value.status_code == 422
        past = task(due_on=hotel_today() - timedelta(days=1))
        assert await code(sales_api.create_task(hotel.rooms, past)) == (
            sales_api.ERR_SALES_DUE_DATE_PAST
        )
        assert await code(sales_api.create_task(hotel.viewer, task())) == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        assert await code(sales_api.create_task(hotel.nobody, task())) == (
            sales_api.ERR_SALES_NOT_FOUND
        )
        assert await code(sales_api.create_task(hotel.events, task(inquiry_id=group.id))) in {
            sales_api.ERR_SALES_NOT_FOUND,
            sales_api.ERR_SALES_FORBIDDEN,
        }
    (created,) = [entry for entry in logs if entry["event"] == "sales.task_created"]
    assert created["rule"] == "manual" and TEXT not in str(created)


async def test_head_of_both_departments_sets_a_task_in_the_assignee_department(
    hotel: Hotel,
) -> None:
    """«Поставить задачу» в «Моих делах» отдела не передаёт: руководитель обоих отделов,
    выбравший сотрудника мероприятий, ставит задачу в его отдел, а не получает 422 по первому
    своему (docs/later, PR #1650)."""
    both = await add_member(hotel.tenant_id, ["rooms:head", "events:head"])
    with tenant_context(hotel.tenant_id):
        given = await sales_api.create_task(both, task(assignee_user_id=hotel.events.user_id))
        own = await sales_api.create_task(both, task())
    assert (given.assignee_user_id, given.department) == (
        hotel.events.user_id,
        sales_api.SalesDepartment.EVENTS,
    )
    assert own.department is ROOMS


async def test_done_by_assignee_deputy_or_head_and_repeat(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        first = await sales_api.create_task(hotel.rooms, task())
        second = await sales_api.create_task(hotel.rooms, task())
        assert await code(sales_api.complete_task(hotel.group_manager, first.id)) == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        assert await code(sales_api.complete_task(hotel.events, first.id)) == (
            sales_api.ERR_SALES_NOT_FOUND
        )
        done = await sales_api.complete_task(hotel.rooms, first.id)
        assert done.done_at is not None and not done.closable
        assert await sales_api.complete_task(hotel.rooms, first.id) == done  # повтор (P-8)
        by_head = await sales_api.complete_task(hotel.rooms_head, second.id)
        assert by_head.done_at is not None
        async with session_scope() as session:
            closer = await session.scalar(
                select(SalesTask.done_by_user_id).where(SalesTask.id == second.id)
            )
    assert closer == hotel.rooms_head.user_id
    with tenant_context(hotel.tenant_id):
        assert await code(sales_api.complete_task(hotel.rooms, uuid.uuid4())) == (
            sales_api.ERR_SALES_NOT_FOUND
        )


async def test_my_tasks_own_deputy_and_heads(hotel: Hotel) -> None:
    unassigned = await create(hotel, rooms_inquiry(4, received_at=utc_now() - timedelta(days=7)))
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        late = await sales_api.create_task(hotel.rooms, task())
        due = await sales_api.create_task(hotel.rooms, task())
        await sales_api.create_task(hotel.rooms, task())  # завтра — не в «Моих делах»
        await set_due(late.id, overdue=True)
        await set_due(due.id, overdue=False)
        await sales_api.run_task_rules()
        mine = await sales_api.list_my_tasks(hotel.rooms)
        assert [t.id for t in mine.overdue] == [late.id]
        assert [t.id for t in mine.today] == [due.id]
        assert mine.overdue[0].behalf_of is None
        # Задача руководителю: запрос без ответственного ждёт дольше нормы.
        head = await sales_api.list_my_tasks(hotel.rooms_head)
        (waiting,) = head.overdue
        assert (waiting.rule, waiting.inquiry_id, waiting.for_heads, waiting.closable) == (
            sales_api.TaskRule.UNASSIGNED,
            unassigned.id,
            True,
            True,
        )
        assert waiting.label == "Назначить ответственного — ждёт дольше нормы"
        assert (await sales_api.list_my_tasks(hotel.group_manager)).overdue == []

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
        covered = await sales_api.list_my_tasks(deputy)
        assert [(t.id, t.behalf_of, t.closable) for t in covered.overdue] == [
            (late.id, hotel.rooms.user_id, True)
        ]
        await sales_api.complete_task(deputy, late.id)
        assert (await sales_api.list_my_tasks(hotel.rooms)).overdue == []


async def test_first_reply_once_metric_and_reply_tasks_closed(hotel: Hotel) -> None:
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.group_manager.user_id)],
        first_reply_minutes=60,
        working_hours={"weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"},
    )
    received = utc_now() - timedelta(hours=3)
    group = await create(hotel, rooms_inquiry(20, received_at=received))
    labels = {"tenant_id": str(hotel.tenant_id), "department": "rooms"}
    before = REGISTRY.get_sample_value("sales_first_reply_seconds_count", labels) or 0
    with tenant_context(hotel.tenant_id):
        await sales_api.run_task_rules()
        (reply,) = await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id)
        assert (reply.rule, reply.assignee_user_id, reply.overdue) == (
            sales_api.TaskRule.FIRST_REPLY,
            hotel.group_manager.user_id,
            True,
        )
        assert await code(sales_api.record_first_reply(hotel.viewer, group.id)) == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        with capture_logs() as logs:
            assert await sales_api.record_first_reply(hotel.group_manager, group.id)
            assert not await sales_api.record_first_reply(hotel.group_manager, group.id)
        assert await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id) == []
        async with session_scope() as session:
            stored = await session.get(SalesInquiry, group.id)
            assert stored is not None and stored.first_reply_at is not None
            closed = await session.get(SalesTask, reply.id)
            assert closed is not None and closed.done_by_user_id == hotel.group_manager.user_id
        await sales_api.run_task_rules()  # ответ был — задача не возвращается
        assert await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id) == []
    after = REGISTRY.get_sample_value("sales_first_reply_seconds_count", labels)
    assert after == before + 1
    seconds = REGISTRY.get_sample_value("sales_first_reply_seconds_sum", labels) or 0
    assert seconds >= 2 * 3600
    assert [e["event"] for e in logs].count("sales.first_reply_recorded") == 1


async def test_phone_reply_of_mail_closes_reply_task_and_counts(hotel: Hotel) -> None:
    """«Ответил по телефону» и ушедшее письмо почты (#1516) ставят первый ответ тем же
    `mark_first_reply`: задача «Ответить клиенту» закрыта, метрика учтена."""
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.group_manager.user_id)],
        first_reply_minutes=60,
        working_hours={"weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"},
    )
    group = await create(hotel, rooms_inquiry(20, received_at=utc_now() - timedelta(hours=3)))
    labels = {"tenant_id": str(hotel.tenant_id), "department": "rooms"}
    before = REGISTRY.get_sample_value("sales_first_reply_seconds_count", labels) or 0
    with tenant_context(hotel.tenant_id):
        await sales_api.run_task_rules()
        (reply,) = await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id)
        await sales_api.mark_replied_by_phone(hotel.group_manager, group.id)
        assert await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id) == []
        async with session_scope() as session:
            closed = await session.get(SalesTask, reply.id)
            assert closed is not None and closed.done_by_user_id == hotel.group_manager.user_id
    assert REGISTRY.get_sample_value("sales_first_reply_seconds_count", labels) == before + 1


async def test_reply_task_leaves_when_inquiry_becomes_outbound(hotel: Hotel) -> None:
    """Источник сменили на LinkedIn: клиент ничего не писал, задача «Ответить клиенту» уходит
    сама — тем же условием, по которому `_reply_wants` её не ставит."""
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.group_manager.user_id)],
        first_reply_minutes=60,
        working_hours={"weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"},
    )
    phoned = rooms_inquiry(20, source="phone", received_at=utc_now() - timedelta(hours=3))
    group = await create(hotel, phoned)
    with tenant_context(hotel.tenant_id):
        await sales_api.run_task_rules()
        (reply,) = await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id)
        assert reply.rule is sales_api.TaskRule.FIRST_REPLY
        outbound = sales_api.InquiryUpdate(source=sales_api.InquirySource.LINKEDIN)
        await sales_api.update_inquiry(hotel.group_manager, group.id, outbound)
        await sales_api.run_task_rules()
        assert await sales_api.list_subject_tasks(hotel.rooms_head, inquiry_id=group.id) == []
