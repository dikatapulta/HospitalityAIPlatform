"""Задачи по правилам (spec 0098 §8, #1514): проход воркера ставит, снимает ушедшие и отдаёт
новому ответственному; повтор — без второй задачи (P-8); подписчики событий; пуш о сроке —
один раз, заместителю и руководителям, без текста задачи."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select, update
from structlog.testing import capture_logs

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales import task_rules
from hospitality.modules.sales.models import SalesInquiry, SalesMilestone
from hospitality.modules.sales.money_models import ReceiptState, SalesReceipt
from hospitality.modules.sales.quote_models import SalesQuote
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    configure,
    create,
    hotel_today,
    make_hotel,
    quote_draft,
    rooms_inquiry,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import current_tenant_id, tenant_context

Rule = sales_api.TaskRule
ROOMS = sales_api.SalesDepartment.ROOMS
LOST = sales_api.InquiryStatus.LOST
ALL_DAY = {"weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"}
TEXT = "Секретный текст задачи"


async def all_day(hotel: Hotel) -> None:
    """Рабочее время круглые сутки — сроки правил не зависят от часа прогона."""
    await configure(
        hotel.tenant_id,
        group_manager_ids=[str(hotel.group_manager.user_id)],
        first_reply_minutes=60,
        working_hours=ALL_DAY,
    )


async def open_tasks(hotel: Hotel) -> set[tuple[Rule, uuid.UUID | None, uuid.UUID | None]]:
    """Открытые задачи отеля: (правило, предмет — запрос или клиент, исполнитель)."""
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(select(SalesTask).where(SalesTask.done_at.is_(None)))
            return {(t.rule, t.inquiry_id or t.client_id, t.assignee_user_id) for t in rows}


async def change(hotel: Hotel, model: Any, row_id: uuid.UUID, **values: Any) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(model).where(model.id == row_id).values(**values))


async def test_reply_rules_follow_the_manager_and_go_away(hotel: Hotel) -> None:
    await all_day(hotel)
    hours_ago = utc_now() - timedelta(hours=3)
    waiting = await create(hotel, rooms_inquiry(4, received_at=hours_ago))
    await create(hotel, rooms_inquiry(5))  # пришёл только что — норма не прошла
    group = await create(hotel, rooms_inquiry(20, received_at=hours_ago))
    assert await sales_api.run_task_rules() == 2
    assert await sales_api.run_task_rules() == 0  # повтор прохода (P-8)
    assert await open_tasks(hotel) == {
        (Rule.UNASSIGNED, waiting.id, None),
        (Rule.FIRST_REPLY, group.id, hotel.group_manager.user_id),
    }
    with tenant_context(hotel.tenant_id):
        await sales_api.take_inquiry(hotel.rooms, waiting.id)
        await sales_api.assign_inquiry_manager(hotel.rooms_head, group.id, hotel.rooms.user_id)
    assert await sales_api.run_task_rules() == 1
    assert await open_tasks(hotel) == {
        (Rule.FIRST_REPLY, waiting.id, hotel.rooms.user_id),
        (Rule.FIRST_REPLY, group.id, hotel.rooms.user_id),
    }
    await change(hotel, SalesInquiry, group.id, status=LOST, lost_reason="price")
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == {(Rule.FIRST_REPLY, waiting.id, hotel.rooms.user_id)}


async def test_silence_agreement_and_settlement(hotel: Hotel) -> None:
    await all_day(hotel)
    today = hotel_today()
    group = await create(hotel, rooms_inquiry(20))
    settled = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        await sales_api.record_first_reply(hotel.group_manager, group.id)
        await sales_api.record_first_reply(hotel.group_manager, settled.id)
        quote = await sales_api.save_quote_draft(hotel.rooms, group.id, quote_draft())
        clients = [
            await sales_api.create_client(
                hotel.rooms,
                sales_api.ClientCreate(
                    kind=sales_api.ClientKind.COMPANY,
                    name=f"ТОО «{name}»",
                    manager_user_id=hotel.rooms.user_id,
                ),
            )
            for name in ("Кончается", "Продлён", "Нескоро")
        ]
        periods = [
            (clients[0], today - timedelta(days=100), today + timedelta(days=10)),
            (clients[1], today - timedelta(days=100), today + timedelta(days=10)),
            (clients[1], today + timedelta(days=11), today + timedelta(days=300)),
            (clients[2], today - timedelta(days=100), today + timedelta(days=100)),
        ]
        for number, (client, start, end) in enumerate(periods):
            await sales_api.add_agreement(
                hotel.rooms,
                client.id,
                sales_api.AgreementInput(number=f"Д-{number}", valid_from=start, valid_to=end),
            )
    sent = utc_now() - timedelta(days=5)
    await change(hotel, SalesQuote, quote.id, status=sales_api.QuoteStatus.SENT, sent_at=sent)
    await change(
        hotel,
        SalesInquiry,
        settled.id,
        status=sales_api.InquiryStatus.CONFIRMED,
        check_in=today - timedelta(days=4),
        check_out=today - timedelta(days=1),
    )
    assert await sales_api.run_task_rules() == 3
    manager = hotel.group_manager.user_id
    assert await open_tasks(hotel) == {
        (Rule.CLIENT_SILENT, group.id, manager),
        (Rule.AGREEMENT_ENDING, clients[0].id, hotel.rooms.user_id),
        (Rule.CLOSE_SETTLEMENT, settled.id, manager),
    }
    await change(hotel, SalesQuote, quote.id, status=sales_api.QuoteStatus.EXPIRED)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            session.add(SalesMilestone(inquiry_id=settled.id, key=sales_api.MilestoneKey.SETTLED))
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == {(Rule.AGREEMENT_ENDING, clients[0].id, hotel.rooms.user_id)}


async def test_quote_expired_and_receipt_events_are_idempotent(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    manager = hotel.group_manager.user_id
    with tenant_context(hotel.tenant_id):
        quote = await sales_api.save_quote_draft(hotel.rooms, group.id, quote_draft())
        expired = sales_api.SalesQuoteStatusChanged(
            quote_id=quote.id,
            inquiry_id=group.id,
            version=1,
            from_status=sales_api.QuoteStatus.SENT,
            to_status=sales_api.QuoteStatus.EXPIRED,
        )
        await sales_api.task_on_quote_status(expired)
        await sales_api.task_on_quote_status(expired)  # повтор доставки
        await sales_api.task_on_quote_status(
            expired.model_copy(update={"to_status": sales_api.QuoteStatus.SENT})
        )

        def receipt(amount: str, inquiry: uuid.UUID | None = None) -> sales_api.ReceiptCreate:
            return sales_api.ReceiptCreate(
                received_on=hotel_today(), amount=Decimal(amount), basis="П/п 1", inquiry_id=inquiry
            )

        own = await sales_api.record_receipt(hotel.group_manager, receipt("1000", group.id))
        other = await sales_api.record_receipt(hotel.rooms, receipt("2000", group.id))
        loose = await sales_api.record_receipt(hotel.rooms, receipt("3000"))
        for read, inquiry_id, closed in (
            (own, group.id, False),
            (other, group.id, True),
            (loose, None, False),
        ):
            event = sales_api.SalesReceiptRecorded(
                receipt_id=read.id,
                inquiry_id=inquiry_id,
                direction=sales_api.ReceiptDirection.IN,
                source=sales_api.ReceiptSource.MANUAL,
                closed_inquiry=closed,
            )
            await sales_api.task_on_receipt(event)
            await sales_api.task_on_receipt(event)
        head = await sales_api.list_my_tasks(hotel.rooms_head)
    assert await open_tasks(hotel) == {
        (Rule.QUOTE_EXPIRED, group.id, manager),
        (Rule.RECEIPT, group.id, manager),
        (Rule.RECEIPT, group.id, None),  # «Оплата по закрытому запросу» — руководителю
        (Rule.RECEIPT, None, None),
    }
    assert len([t for t in [*head.overdue, *head.today] if t.rule is Rule.RECEIPT]) == 2
    await change(hotel, SalesReceipt, loose.id, state=ReceiptState.FOREIGN, foreign_reason="x")
    await change(hotel, SalesInquiry, group.id, status=LOST, lost_reason="price")
    await sales_api.run_task_rules()
    assert await open_tasks(hotel) == {
        (Rule.RECEIPT, group.id, manager),
        (Rule.RECEIPT, group.id, None),
    }


async def test_push_once_to_assignee_deputy_and_heads(hotel: Hotel) -> None:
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
                permissions=frozenset({sales_api.SalesPermission.WORK}),
            ),
        )
        due_task, old_task, later_task = [
            await sales_api.create_task(
                hotel.rooms,
                sales_api.TaskCreate(text=TEXT, due_on=today + timedelta(days=1)),
            )
            for _ in range(3)
        ]
        loose = await sales_api.record_receipt(
            hotel.rooms,
            sales_api.ReceiptCreate(received_on=today, amount=Decimal(1000), basis="П/п 2"),
        )
        await sales_api.task_on_receipt(
            sales_api.SalesReceiptRecorded(
                receipt_id=loose.id,
                inquiry_id=None,
                direction=sales_api.ReceiptDirection.IN,
                source=sales_api.ReceiptSource.MANUAL,
            )
        )
    now = utc_now()
    await change(hotel, SalesTask, due_task.id, due_at=now - timedelta(minutes=1))
    await change(hotel, SalesTask, old_task.id, due_at=now - timedelta(days=2))
    with tenant_context(hotel.tenant_id):
        pushes = await sales_api.tasks_to_push()
        assert {(p.body, p.user_ids) for p in pushes} == {
            ("Срок: Дело", frozenset({hotel.rooms.user_id, hotel.events.user_id})),
            ("Срок: Поступление — отнести к вехе", frozenset({hotel.rooms_head.user_id})),
        }
        assert all(TEXT not in p.body for p in pushes)
        await sales_api.mark_tasks_pushed([p.task_id for p in pushes])
        assert await sales_api.tasks_to_push() == []
        async with session_scope() as session:
            pushed = {
                task_id: at
                for task_id, at in await session.execute(select(SalesTask.id, SalesTask.pushed_at))
            }
    assert pushed[old_task.id] is not None  # давний — отмечен без пуша
    assert pushed[later_task.id] is None


async def test_disabled_hotel_is_skipped_and_pass_age_is_kept(hotel: Hotel) -> None:
    other = await make_hotel("hotel-sales-off")
    await create(other, rooms_inquiry(4, received_at=utc_now() - timedelta(days=7)))
    await configure(other.tenant_id, sales_enabled=False)
    await sales_api.run_task_rules()
    assert await open_tasks(other) == set()
    with tenant_context(other.tenant_id):
        assert await sales_api.tasks_to_push() == []
    age = REGISTRY.get_sample_value("sales_task_pass_age_seconds")
    assert age is not None and age < 60


async def test_failed_hotel_does_not_stop_the_pass(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = await make_hotel("hotel-sales-broken")
    await all_day(hotel)
    await create(hotel, rooms_inquiry(4, received_at=utc_now() - timedelta(days=7)))
    real = task_rules._pass_for_tenant

    async def flaky() -> int:
        if current_tenant_id() == broken.tenant_id:
            raise RuntimeError("database went away")
        return await real()

    monkeypatch.setattr(task_rules, "_pass_for_tenant", flaky)
    with capture_logs() as logs:
        await sales_api.run_task_rules()

    failed = [entry for entry in logs if entry["event"] == "sales.task_pass_failed"]
    assert [entry["tenant_id"] for entry in failed] == [str(broken.tenant_id)]
    assert failed[0]["error_code"] == sales_api.ERR_SALES_TASK_RULES_FAILED
    assert any(entry["event"] == "sales.task_pass_finished" for entry in logs)
    assert await open_tasks(hotel) != set()
