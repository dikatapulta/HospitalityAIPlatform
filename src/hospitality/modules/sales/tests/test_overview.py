"""Обзор отдела и планы (spec 0098 §8, #1514): «Подтверждено» по ночам месяца или по дню
принятия, план — последняя строка, четыре вопроса, «Получено» — только подтверждённое, «Не
смогли продать», показатели сотрудников — только руководителю, права."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesPayment
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    TIMEZONE,
    Hotel,
    configure,
    create,
    fake_redis,
    hotel_today,
    rooms_inquiry,
    signer,
)
from hospitality.modules.sales.tests.test_money import confirm, manual, part, payment
from hospitality.modules.sales.tests.test_quotes import LETTERHEAD
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

D = Decimal
ROOMS = sales_api.SalesDepartment.ROOMS


def next_month(day: date) -> date:
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def accepted_group(hotel: Hotel, check_in: date) -> sales_api.InquiryRead:
    """Группа 30 номеров × 5 ночей × 25 000, версия принята клиентом."""
    group = await create(hotel, rooms_inquiry(30))
    draft = sales_api.QuoteDraftInput.model_validate(
        {
            "lines": [
                {
                    "kind": "room",
                    "room_type": "Стандарт",
                    "rooms": 30,
                    "check_in": check_in,
                    "check_out": check_in + timedelta(days=5),
                    "price": "25000",
                }
            ]
        }
    )
    quote = await sales_api.save_quote_draft(hotel.rooms, group.id, draft)
    await sales_api.submit_quote(hotel.rooms, quote.id)
    await sales_api.approve_quote(hotel.rooms_head, quote.id, sales_api.QuoteApproval())
    await sales_api.mark_availability_checked(hotel.rooms, group.id)
    await sales_api.send_quote(hotel.rooms, quote.id)
    await sales_api.mark_quote_answer(
        hotel.rooms, quote.id, sales_api.QuoteAnswer(accepted=True, basis="Письмо клиента")
    )
    return group


async def test_confirmed_by_nights_plan_and_staff(hotel: Hotel) -> None:
    await configure(
        hotel.tenant_id, group_manager_ids=[str(hotel.group_manager.user_id)], letterhead=LETTERHEAD
    )
    this_month = hotel_today().replace(day=1)
    later = next_month(this_month)
    with tenant_context(hotel.tenant_id):
        group = await accepted_group(hotel, later + timedelta(days=2))
        plan = sales_api.TargetSet(
            user_id=hotel.group_manager.user_id, department=ROOMS, month=later, amount=D(5_000_000)
        )
        await sales_api.set_target(hotel.rooms_head, plan)
        await sales_api.set_target(
            hotel.rooms_head, plan.model_copy(update={"amount": D(3_000_000)})
        )
        assert await code(sales_api.set_target(hotel.rooms, plan)) == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        with pytest.raises(AppError) as caught:
            await sales_api.set_target(
                hotel.rooms_head, plan.model_copy(update={"user_id": hotel.events.user_id})
            )
        assert caught.value.status_code == 422
        assert await sales_api.list_targets(hotel.rooms_head, ROOMS, later) == {
            hotel.group_manager.user_id: D(3_000_000)
        }

        head = await sales_api.department_overview(hotel.rooms_head, ROOMS, later)
        now = await sales_api.department_overview(hotel.rooms_head, ROOMS, this_month)
        seen = await sales_api.department_overview(hotel.viewer, ROOMS, later)
        assert await code(sales_api.department_overview(hotel.rooms, ROOMS, later)) == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        assert await code(sales_api.department_overview(hotel.events, ROOMS, later)) == (
            sales_api.ERR_SALES_NOT_FOUND
        )
    assert (head.confirmed, head.plan, head.delivered) == (D(3_750_000), D(3_000_000), None)
    assert (now.confirmed, now.in_work) == (D(0), D(0))
    assert head.staff is not None
    (row,) = head.staff
    assert (row.user_id, row.confirmed, row.plan) == (
        hotel.group_manager.user_id,
        D(3_750_000),
        D(3_000_000),
    )
    assert seen.staff is None and seen.confirmed == head.confirmed  # сотрудников — руководителю
    assert [i.number for i in now.inquiries] == [group.number]

    # Подтверждено по дню, когда клиент принял версию, — весь итог в этом месяце.
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.group_manager.user_id)],
        letterhead=LETTERHEAD,
        plan_basis="accepted",
    )
    with tenant_context(hotel.tenant_id):
        now = await sales_api.department_overview(hotel.rooms_head, ROOMS, this_month)
    assert now.confirmed == D(3_750_000)


async def test_four_questions_received_and_lost(
    hotel: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    today = hotel_today()
    staff = await signer(hotel, ["rooms:member"])
    waiting = await create(hotel, rooms_inquiry(4, received_at=utc_now() - timedelta(days=7)))
    lost = await create(hotel, rooms_inquiry(5))
    with tenant_context(hotel.tenant_id):
        actor = await sales_api.load_sales_actor(staff)
        paid = await payment(actor, waiting.id, "100000")
        late = await payment(actor, waiting.id, "50000")
        await payment(actor, waiting.id, "30000")
        receipt = await sales_api.record_receipt(actor, manual("100000", inquiry_id=waiting.id))
        allocated = await sales_api.allocate_receipt(actor, receipt.id, [part(paid.id, "100000")])
        await confirm(staff, allocated)
        # Отнесено, но не подтверждено — в «Получено» не входит.
        other = await sales_api.record_receipt(actor, manual("20000", inquiry_id=waiting.id))
        await sales_api.allocate_receipt(actor, other.id, [part(late.id, "20000")])
        await sales_api.change_inquiry_status(
            actor,
            lost.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="no_rooms"),
        )
        async with session_scope() as session:
            await session.execute(
                update(SalesPayment)
                .where(SalesPayment.id == late.id)
                .values(due_date=today - timedelta(days=1))
            )
        await sales_api.run_task_rules()
        overview = await sales_api.department_overview(hotel.rooms_head, ROOMS, today)
    assert (overview.unassigned, overview.over_norm) == (1, 1)
    assert [(b.key, b.count) for b in overview.open_by_status] == [("new", 1)]
    assert (overview.expected, overview.expected_count) == (D(30000), 1)
    assert (overview.overdue, overview.overdue_count) == (D(50000), 1)
    assert [(b.key, b.count) for b in overview.overdue_tasks] == [("unassigned", 1)]
    assert overview.received == D(100000)
    assert [(b.key, b.count) for b in overview.lost_reasons] == [("no_rooms", 1)]
    assert [(s.number, s.reason, s.amount) for s in overview.cannot_sell] == [
        (lost.number, "no_rooms", None)
    ]
    arrived = waiting.received_at.astimezone(ZoneInfo(TIMEZONE)).date()
    received_this_month = 2 if arrived.replace(day=1) == today.replace(day=1) else 1
    assert overview.received_inquiries == received_this_month
    assert sum(b.count for b in overview.sources) == received_this_month


async def test_outbound_inquiry_has_no_first_reply_norm(hotel: Hotel) -> None:
    """Запрос из новости или LinkedIn (#1524): клиент не писал и ответа не ждёт — ни «дольше
    нормы», ни задачи «Ответить клиенту», ни времени ответа сотрудника; у почты всё это есть."""
    week_ago = utc_now() - timedelta(days=7)
    with tenant_context(hotel.tenant_id):
        news = await create(hotel, rooms_inquiry(3, source="news", received_at=week_ago))
        mail = await create(hotel, rooms_inquiry(3, received_at=week_ago))
        for inquiry in (news, mail):
            await sales_api.take_inquiry(hotel.rooms, inquiry.id)
        await sales_api.run_task_rules()
        tasks = {
            inquiry.id: [
                task.rule
                for task in await sales_api.list_subject_tasks(hotel.rooms, inquiry_id=inquiry.id)
            ]
            for inquiry in (news, mail)
        }
        assert tasks == {news.id: [], mail.id: [sales_api.TaskRule.FIRST_REPLY]}
        month = week_ago.astimezone(ZoneInfo(TIMEZONE)).date().replace(day=1)
        overview = await sales_api.department_overview(hotel.rooms_head, ROOMS, month)
        assert overview.over_norm == 1

        await sales_api.record_first_reply(hotel.rooms, news.id)
        overview = await sales_api.department_overview(hotel.rooms_head, ROOMS, month)
        assert overview.staff is not None
        assert [row.first_reply_seconds for row in overview.staff] == [None]
