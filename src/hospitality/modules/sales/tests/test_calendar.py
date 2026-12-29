"""Лента календаря по личной ссылке (spec 0100 §9, #1526): в ленте — сроки запросов сотрудника
без имён, названий клиентов и сумм (тест сверяет поля); в базе — хэш, а не токен; новая ссылка
гасит прежнюю, отозванная, чужого отеля и ссылка сотрудника без отметки — не открываются."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.calendar_ics import CalendarEvent, render_calendar
from hospitality.modules.sales.calendar_models import SalesCalendarToken
from hospitality.modules.sales.task_schemas import MANUAL_LABEL
from hospitality.modules.sales.tests.conftest import (
    TIMEZONE,
    Hotel,
    configure,
    create,
    hotel_today,
    make_hotel,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_money import payment
from hospitality.platform.models import MembershipStatus, TenantMembership
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

CLIENT = "ТОО Ромашка Плюс"
SUMMARY = "Конференция нефтяников, Айгерим Сапарова"
TASK_TEXT = "Перезвонить Айгерим Сапаровой +7 701 111 22 33"
AMOUNT = "777777"
# Свойства, которые лента вправе нести; всё прочее уехало бы к серверам календаря.
ALLOWED = {
    "BEGIN",
    "END",
    "VERSION",
    "PRODID",
    "CALSCALE",
    "METHOD",
    "X-WR-CALNAME",
    "REFRESH-INTERVAL",
    "X-PUBLISHED-TTL",
    "UID",
    "DTSTAMP",
    "DTSTART",
    "DTEND",
    "SUMMARY",
    "TRANSP",
}
LABELS = {MANUAL_LABEL, *sales_api.RULE_LABELS.values()}


def unfold(text: str) -> list[str]:
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    return text.replace("\r\n ", "").split("\r\n")[:-1]


def summaries(text: str) -> list[str]:
    return [line.removeprefix("SUMMARY:") for line in unfold(text) if line.startswith("SUMMARY:")]


def event_starts(text: str) -> dict[str, str]:
    """Надпись события → его DTSTART (как есть, с параметром)."""
    lines = unfold(text)
    result: dict[str, str] = {}
    start = ""
    for line in lines:
        if line.startswith("DTSTART"):
            start = line
        if line.startswith("SUMMARY:"):
            result[line.removeprefix("SUMMARY:")] = start
    return result


async def feed(hotel: Hotel, token: str) -> str | None:
    with tenant_context(hotel.tenant_id):
        return await sales_api.calendar_feed(token)


async def subscribe(hotel: Hotel, actor: sales_api.SalesActor) -> str:
    with tenant_context(hotel.tenant_id):
        return await sales_api.subscribe_calendar(actor)


async def test_feed_carries_own_deadlines_without_names_titles_or_sums(hotel: Hotel) -> None:
    today = hotel_today()
    tomorrow = today + timedelta(days=1)
    manager = hotel.group_manager
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name=CLIENT)
        )
    group = await create(hotel, rooms_inquiry(20, summary=SUMMARY, client_id=client.id))
    other = await create(hotel, rooms_inquiry(3, summary="Свой запрос коллеги"))
    with tenant_context(hotel.tenant_id):
        await sales_api.record_first_reply(manager, group.id)
        await sales_api.set_group_deadlines(
            manager,
            group.id,
            sales_api.GroupDeadlinesWrite(hold=tomorrow, prepayment=today + timedelta(days=5)),
        )
        await payment(manager, group.id, AMOUNT)
        await sales_api.create_task(
            manager,
            sales_api.TaskCreate(
                text=TASK_TEXT, due_on=tomorrow, due_time=time(10, 0), inquiry_id=group.id
            ),
        )
        await sales_api.create_task(
            hotel.rooms,
            sales_api.TaskCreate(text="Чужое дело", due_on=tomorrow, inquiry_id=other.id),
        )
        await sales_api.run_task_rules()  # задача «Придержка … до» — срок уже в ленте днём
    text = await feed(hotel, await subscribe(hotel, manager))
    assert text is not None

    for line in unfold(text):
        name = re.split(r"[:;]", line, maxsplit=1)[0]
        assert name in ALLOWED, line
    leaks = (CLIENT, "Ромашка", SUMMARY, "Сапаров", TASK_TEXT, "111 22 33", AMOUNT, "777 777")
    for forbidden in leaks:
        assert forbidden not in text
    assert manager.staff.display_name not in text
    for summary in summaries(text):
        label, _, number = summary.rpartition(" · ")
        assert label in LABELS and re.fullmatch(r"П-\d+", number), summary

    n = group.number
    due = datetime.combine(tomorrow, time(10, 0), tzinfo=ZoneInfo(TIMEZONE)).astimezone(UTC)
    assert event_starts(text) == {
        f"Дело · П-{n}": f"DTSTART:{due:%Y%m%dT%H%M%SZ}",
        f"Придержка номеров группы · П-{n}": f"DTSTART;VALUE=DATE:{tomorrow:%Y%m%d}",
        f"Предоплата группы · П-{n}": f"DTSTART;VALUE=DATE:{today + timedelta(days=5):%Y%m%d}",
        f"Список гостей группы · П-{n}": f"DTSTART;VALUE=DATE:{today + timedelta(days=27):%Y%m%d}",
    }
    assert f"П-{other.number}" not in text  # лента личная: дело коллеги — в его ленте
    assert "X-WR-CALNAME:Сроки продаж" in text


async def test_link_is_a_hash_renewed_and_revoked(hotel: Hotel) -> None:
    first = await subscribe(hotel, hotel.rooms)
    with tenant_context(hotel.tenant_id):
        assert await sales_api.calendar_issued_at(hotel.rooms) is not None
        async with session_scope() as session:
            stored = list(await session.scalars(select(SalesCalendarToken.token_hash)))
    assert len(first) >= 43 and stored == [sales_api.hash_calendar_token(first)]
    assert first not in stored[0]
    assert await feed(hotel, first) is not None

    second = await subscribe(hotel, hotel.rooms)
    assert second != first
    assert await feed(hotel, first) is None
    assert await feed(hotel, second) is not None

    with tenant_context(hotel.tenant_id):
        await sales_api.revoke_calendar(hotel.rooms)
        await sales_api.revoke_calendar(hotel.rooms)  # ссылки уже нет — тихо
        assert await sales_api.calendar_issued_at(hotel.rooms) is None
    assert await feed(hotel, second) is None
    assert await feed(hotel, "") is None
    assert await feed(hotel, "x" * 200) is None


async def test_link_dies_with_owner_mark_and_section(hotel: Hotel) -> None:
    token = await subscribe(hotel, hotel.rooms)
    assert await feed(hotel, token) is not None

    await configure(hotel.tenant_id, sales_enabled=False)
    assert await feed(hotel, token) is None
    await configure(hotel.tenant_id)
    assert await feed(hotel, token) is not None

    member = (
        TenantMembership.user_id == hotel.rooms.user_id,
        TenantMembership.tenant_id == hotel.tenant_id,
    )
    async with platform_session_scope() as session:
        await session.execute(update(TenantMembership).where(*member).values(sales_access=[]))
    assert await feed(hotel, token) is None
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(*member)
            .values(sales_access=["rooms:member"], status=MembershipStatus.REVOKED)
        )
    assert await feed(hotel, token) is None


async def test_link_of_another_hotel_is_unknown(hotel: Hotel) -> None:
    token = await subscribe(hotel, hotel.rooms)
    other = await make_hotel("hotel-other")
    assert await feed(other, token) is None
    assert await feed(hotel, token) is not None


async def test_subscribe_needs_the_mark(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as caught:
        await sales_api.subscribe_calendar(hotel.nobody)
    assert caught.value.code == sales_api.ERR_SALES_NOT_FOUND


def test_render_folds_long_lines_and_escapes_text() -> None:
    summary = "Бесплатное уменьшение группы, длинная надпись; ещё длиннее \\ · П-12345"
    text = render_calendar(
        [
            CalendarEvent(
                uid="sales-task-1", summary=summary, starts_at=datetime(2026, 12, 23, 9, tzinfo=UTC)
            ),
            CalendarEvent(uid="sales-deadline-2-hold", summary="Придержка", day=date(2026, 12, 31)),
        ],
        name="Сроки продаж",
        stamp=datetime(2026, 12, 23, tzinfo=UTC),
    )
    physical = text.split("\r\n")[:-1]
    assert all(len(line.encode()) <= 75 for line in physical)
    assert any(line.startswith(" ") for line in physical)  # свёрнуто
    lines = unfold(text)
    escaped = summary.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
    assert f"SUMMARY:{escaped}" in lines
    assert "DTSTART:20261223T090000Z" in lines and "DTEND:20261223T091500Z" in lines
    assert "DTSTART;VALUE=DATE:20261231" in lines and "DTEND;VALUE=DATE:20270101" in lines
    with pytest.raises(ValueError):
        render_calendar(
            [CalendarEvent(uid="u", summary="s", starts_at=datetime(2026, 12, 23))],  # noqa: DTZ001
            name="n",
            stamp=datetime(2026, 12, 23, tzinfo=UTC),
        )
