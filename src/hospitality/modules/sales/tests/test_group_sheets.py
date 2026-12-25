"""Сроки группы, лист для служб и «Принято», страница службы, наличие «ночь × категория»,
строки списка гостей в сроках хранения и «Стереть данные человека» (spec 0098 §5–§6,
spec 0108 §5)."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales import retention
from hospitality.modules.sales.group_models import SalesRoomingRow
from hospitality.modules.sales.models import InquiryStatus, SalesInquiry
from hospitality.modules.sales.tests.conftest import (
    TIMEZONE,
    Hotel,
    configure,
    create,
    hotel_today,
    quote_draft,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_rooming import _csv, _d
from hospitality.platform.config import TENANT_CONFIG_INVALID_ERROR_CODE
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Key = sales_api.DeadlineKey


async def test_deadlines_by_rule_by_hand_and_due(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, hold_days=21, final_list_days=3)
    group = await create(hotel, rooms_inquiry(20))
    check_in = hotel_today() + timedelta(days=30)
    with tenant_context(hotel.tenant_id):
        card = await sales_api.get_group(hotel.rooms, group.id)
        by_key = {item.key: item for item in card.deadlines}
        assert by_key[Key.HOLD].due == check_in - timedelta(days=21)
        assert by_key[Key.FINAL_LIST].due == check_in - timedelta(days=3)
        assert by_key[Key.PREPAYMENT].due is None and not by_key[Key.HOLD].manual
        manual = hotel_today() + timedelta(days=5)
        set_card = await sales_api.set_group_deadlines(
            hotel.rooms, group.id, sales_api.GroupDeadlinesWrite(prepayment=manual)
        )
        assert {item.key: (item.due, item.manual) for item in set_card.deadlines}[
            Key.PREPAYMENT
        ] == (manual, True)
        with pytest.raises(AppError) as past:
            await sales_api.set_group_deadlines(
                hotel.rooms,
                group.id,
                sales_api.GroupDeadlinesWrite(hold=hotel_today() - timedelta(days=1)),
            )
        due = await sales_api.group_deadlines_due(hotel_today() + timedelta(days=10))
        with pytest.raises(AppError) as viewer:
            await sales_api.set_group_deadlines(
                hotel.viewer, group.id, sales_api.GroupDeadlinesWrite()
            )
        cleared = await sales_api.set_group_deadlines(
            hotel.rooms, group.id, sales_api.GroupDeadlinesWrite()
        )
    assert past.value.code == sales_api.ERR_SALES_DUE_DATE_PAST
    assert viewer.value.code == sales_api.ERR_SALES_FORBIDDEN
    assert [(item.number, item.key, item.due) for item in due] == [
        (group.number, Key.HOLD, check_in - timedelta(days=21)),
        (group.number, Key.PREPAYMENT, manual),
    ]
    assert not any(item.manual for item in cleared.deadlines)


async def test_sheet_versions_acks_and_service_page(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    check_in = hotel_today() + timedelta(days=30)
    out = check_in + timedelta(days=3)
    two = _csv("Иванов;Иван;;;;;", f"Петров;Пётр;;{_d(check_in)};{_d(out)};;")
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as no_services:
        await sales_api.send_sheet(hotel.rooms, group.id, sales_api.SheetInput())
    await configure(hotel.tenant_id, group_sheet_services=["reception", "kitchen"])
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(hotel.rooms, group.id, two)
        first = await sales_api.send_sheet(
            hotel.rooms, group.id, sales_api.SheetInput(arrival_time="14:00", meals="Завтраки")
        )
        same = await sales_api.send_sheet(
            hotel.rooms, group.id, sales_api.SheetInput(arrival_time="14:00", meals="Завтраки")
        )
        card = await sales_api.get_inquiry(hotel.rooms, group.id)
        kitchen = await sales_api.service_sheets({"kitchen"}, sees_all=False, today=hotel_today())
        await sales_api.ack_sheet(hotel.rooms.user_id, {"kitchen"}, first.id)
        await sales_api.upload_rooming(hotel.rooms, group.id, two + "\nСидорова;Анна;;;;;".encode())
        second = await sales_api.send_sheet(
            hotel.rooms, group.id, sales_api.SheetInput(arrival_time="15:00", meals="Завтраки")
        )
        with pytest.raises(AppError) as old_version:
            await sales_api.ack_sheet(hotel.rooms.user_id, {"kitchen"}, first.id)
        with pytest.raises(AppError) as not_mine:
            await sales_api.ack_sheet(hotel.rooms.user_id, {"housekeeping"}, second.id)
        reception = await sales_api.service_sheets(
            {"reception"}, sees_all=False, today=hotel_today()
        )
        other = await sales_api.service_sheets(
            {"housekeeping"}, sees_all=False, today=hotel_today()
        )
        acked = await sales_api.ack_sheet(hotel.group_manager.user_id, {"reception"}, second.id)
        again = await sales_api.ack_sheet(hotel.group_manager.user_id, {"reception"}, second.id)
        versions = await sales_api.list_sheets(hotel.rooms, group.id)
    assert no_services.value.code == sales_api.ERR_SALES_SETTING_MISSING
    assert (first.version, first.guests, first.changes) == (1, 2, [])
    assert first.rooms == [sales_api.SheetRooms(room_type="Номер", rooms=20)]
    assert same.id == first.id
    assert sales_api.MilestoneKey.SERVICES_NOTIFIED in {m.key for m in card.milestones}
    assert [item.my_services for item in kitchen] == [["kitchen"]]
    assert kitchen[0].guests_list is None
    assert second.version == 2 and second.acks == []
    assert second.changes == [
        "Время заезда 14:00 → 15:00",
        "Гостей 2 → 3",
        "Список гостей: версия 2",
    ]
    assert old_version.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
    assert not_mine.value.code == sales_api.ERR_SALES_NOT_FOUND
    assert reception[0].sheet.id == second.id
    assert [row.last_name for row in reception[0].guests_list or []] == [
        "Иванов",
        "Петров",
        "Сидорова",
    ]
    assert other == []
    assert acked.pending_services == again.pending_services == ["kitchen"]
    assert [sheet.version for sheet in versions] == [2, 1]


async def test_sheet_awaiting_ack_inside_the_window(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, group_sheet_services=["reception"], sheet_ack_hours=48)
    group = await create(hotel, rooms_inquiry(20, days_ahead=1, guests_count=40))
    later = await create(hotel, rooms_inquiry(20, days_ahead=20, guests_count=40))
    with tenant_context(hotel.tenant_id):
        for inquiry in (group, later):
            await sales_api.send_sheet(hotel.rooms, inquiry.id, sales_api.SheetInput())
        waiting = await sales_api.sheets_awaiting_ack(utc_now())
        sheet = (await sales_api.list_sheets(hotel.rooms, group.id))[0]
        await sales_api.ack_sheet(hotel.rooms.user_id, {"reception"}, sheet.id)
        after = await sales_api.sheets_awaiting_ack(utc_now())
    assert [(item.number, item.pending_services) for item in waiting] == [
        (group.number, ["reception"])
    ]
    assert after == []


async def test_night_table_counts_rooms_by_category(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        header = await sales_api.night_table(hotel.rooms, group.id)
        await sales_api.save_quote_draft(hotel.rooms, group.id, quote_draft(12))
        table = await sales_api.night_table(hotel.rooms, group.id)
    assert header.categories == ["Номер"] and len(header.rows) == 3
    assert header.rows[0].cells[0].needed == 20 and header.rows[0].cells[0].pms_free is None
    assert table.categories == ["Стандарт"] and len(table.rows) == 5
    assert {row.needed for row in table.rows} == {12}
    assert table.hotel_free_min is None


async def test_rooming_rows_leave_with_guest_data_term_and_on_erasure(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    other = await create(hotel, rooms_inquiry(20))
    rows = _csv("Иванов;Иван;;;;Петров Пётр;", "Петров;Пётр;;;;Иванов Иван;диабет")
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(hotel.rooms, group.id, rows)
        await sales_api.upload_rooming(hotel.rooms, other.id, rows)
        found = await sales_api.find_person(sales_api.PersonQuery(name=" петров  пётр"))
        assert [(row.inquiry_number, row.full_name) for row in found.guest_rows] == [
            (group.number, "Петров Пётр"),
            (other.number, "Петров Пётр"),
        ]
        erased = await sales_api.erase_person(
            sales_api.PersonQuery(name="Петров Пётр"), confirm=found.total
        )
        card = await sales_api.get_group(hotel.rooms, group.id)
        repeat = await sales_api.find_person(sales_api.PersonQuery(name="Петров Пётр"))
        # Группа выехала дольше срока данных гостя назад — строки списка уходят.
        async with session_scope() as session:
            await session.execute(
                update(SalesInquiry)
                .where(SalesInquiry.id == group.id)
                .values(
                    check_in=hotel_today() - timedelta(days=94),
                    check_out=hotel_today() - timedelta(days=91),
                )
            )
        first = await sales_api.enforce_sales_retention(utc_now())
        second = await sales_api.enforce_sales_retention(utc_now())
        async with session_scope() as session:
            left = await session.scalar(select(func.count()).select_from(SalesRoomingRow))
    assert erased.guest_rows_anonymized == 2 and repeat.total == 0
    assert card.rooming is not None
    assert [(row.last_name, row.roommate, row.note) for row in card.rooming.rows] == [
        ("Иванов", None, None),
        (sales_api.SCRUBBED_GUEST, None, None),
    ]
    assert (first.rooming_rows_deleted, second.rooming_rows_deleted, left) == (2, 0, 2)


async def test_rooming_term_is_counted_in_hotel_days(hotel: Hotel) -> None:
    """Час ночи отеля, в UTC ещё вчера: 91-й день после выезда — строки уходят, 90-й — ещё нет
    (§9, #1761). Группа без дат, закрытая в брони, — по моменту закрытия."""
    night = datetime.combine(hotel_today(), time(1), tzinfo=ZoneInfo(TIMEZONE))
    booked: dict[str, Any] = {"status": InquiryStatus.TRANSFERRED}
    dateless = {**booked, "check_in": None, "check_out": None}
    ages: dict[str, dict[str, Any]] = {
        "due": {"check_out": hotel_today() - timedelta(days=91)},
        "last_day": {"check_out": hotel_today() - timedelta(days=90)},
        "closed_due": {**dateless, "closed_at": night - timedelta(days=90, minutes=1)},
        "closed_fresh": {**dateless, "closed_at": night - timedelta(days=90, minutes=-1)},
    }
    numbers: dict[str, int] = {}
    for name, values in ages.items():
        group = await create(hotel, rooms_inquiry(20))
        numbers[name] = group.number
        if "check_in" not in values:
            values = {**values, "check_in": hotel_today() - timedelta(days=94)}
        with tenant_context(hotel.tenant_id):
            await sales_api.upload_rooming(hotel.rooms, group.id, _csv("Иванов;Иван;;;;;"))
            async with session_scope() as session:
                await session.execute(
                    update(SalesInquiry).where(SalesInquiry.id == group.id).values(**values)
                )
    with tenant_context(hotel.tenant_id):
        done = await sales_api.enforce_sales_retention(night.astimezone(UTC))
        left = await sales_api.find_person(sales_api.PersonQuery(name="Иванов Иван"))
    assert done.rooming_rows_deleted == 2
    assert [row.inquiry_number for row in left.guest_rows] == [
        numbers["last_day"],
        numbers["closed_fresh"],
    ]


async def test_rooming_rows_leave_even_when_the_config_is_unreadable(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Срок данных гостя — срок платформы: конфиг отеля не прочитан — граница по дню UTC, а
    строки всё равно уходят (§5)."""
    group = await create(hotel, rooms_inquiry(20))
    day = utc_now().date()

    async def unreadable(*_: object) -> None:
        raise AppError(code=TENANT_CONFIG_INVALID_ERROR_CODE, message="drift", status_code=500)

    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(hotel.rooms, group.id, _csv("Иванов;Иван;;;;;"))
        monkeypatch.setattr(retention, "load_tenant_config", unreadable)
        removed = []
        for age in (90, 91):
            async with session_scope() as session:
                dates = {
                    "check_in": day - timedelta(days=94),
                    "check_out": day - timedelta(days=age),
                }
                await session.execute(update(SalesInquiry).values(**dates))
            noon = datetime.combine(day, time(12), tzinfo=UTC)
            removed.append((await sales_api.enforce_sales_retention(noon)).rooming_rows_deleted)
    assert removed == [0, 1]


async def test_roommate_mention_goes_in_any_word_order_without_own_row(hotel: Hotel) -> None:
    """«Стереть данные человека» снимает его упоминание соседом в любом порядке слов и с «е»
    вместо «ё» — и в списке, где своей строки у него нет (docs/later, PR #1651)."""
    group = await create(hotel, rooms_inquiry(20))
    rows = _csv("Иванов;Иван;;;;Пётр  Петров;", "Сидоров;Олег;;;;петров петр;", "Ким;Анна;;;;;")
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(hotel.rooms, group.id, rows)
        query = sales_api.PersonQuery(name="Петров Пётр")
        found = await sales_api.find_person(query)
        assert found.guest_rows == []
        await sales_api.erase_person(query, confirm=found.total)
        card = await sales_api.get_group(hotel.rooms, group.id)
    assert card.rooming is not None
    assert [(row.last_name, row.roommate) for row in card.rooming.rows] == [
        ("Иванов", None),
        ("Сидоров", None),
        ("Ким", None),
    ]


async def test_lost_group_list_and_sheet_texts_leave_with_the_feed(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, group_sheet_services=["reception"])
    group = await create(hotel, rooms_inquiry(20))
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(hotel.rooms, group.id, _csv("Иванов;Иван;;;;;"))
        await sales_api.send_sheet(
            hotel.rooms, group.id, sales_api.SheetInput(wishes="Иванову — номер у лифта")
        )
        long_ago = datetime.combine(
            hotel_today() - timedelta(days=400), time(12), tzinfo=utc_now().tzinfo
        )
        async with session_scope() as session:
            await session.execute(
                update(SalesInquiry)
                .where(SalesInquiry.id == group.id)
                .values(status=InquiryStatus.LOST, lost_reason="price", closed_at=long_ago)
            )
        done = await sales_api.enforce_sales_retention(utc_now())
        sheet = (await sales_api.list_sheets(hotel.rooms, group.id))[0]
    assert done.rooming_rows_deleted == 1 and done.inquiries_anonymized == 1
    assert sheet.wishes is None and sheet.guests == 1
