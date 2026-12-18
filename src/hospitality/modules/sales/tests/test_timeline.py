"""Лента запроса и история общения (spec 0098 §7, Н-4, #1602): «Записать» звонок с обещанием —
задача; лента собирает записи всех частей раздела; каждая таблица со ссылкой на запрос названа
в ленте или с причиной вне её; права и проверки записи; тексты записей — в сроках и стирании."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.group_models import SalesRoomingVersion, SalesSheet
from hospitality.modules.sales.mail_models import (
    MessageChannel,
    MessageDirection,
    SalesMessage,
)
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.money_models import ReceiptDirection, ReceiptSource, SalesReceipt
from hospitality.modules.sales.scrub import scrub_inquiries
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    create,
    hotel_today,
    quote_draft,
    rooms_inquiry,
)
from hospitality.modules.sales.timeline_models import SalesNote
from hospitality.shared.db import Base, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

K = sales_api.TimelineKind
ABOUT = "Обсудили трансфер, директор Иванова просит этаж повыше"
PROMISE = "Прислать предложение на 20 номеров"


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


def note(**fields: Any) -> sales_api.NoteCreate:
    return sales_api.NoteCreate.model_validate(
        {"kind": "call", "happened_on": hotel_today(), "about": ABOUT, **fields}
    )


async def client_with_contact(hotel: Hotel, name: str = "ТОО Ромашка") -> tuple[uuid.UUID, uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name=name)
        )
        contact = await sales_api.add_contact(
            hotel.rooms,
            client.id,
            sales_api.ContactInput(
                full_name="Анна Иванова", email="anna@romashka.kz", phone="+7 701 555 11 22"
            ),
        )
    return client.id, contact.id


async def add_letter(inquiry_id: uuid.UUID, subject: str = "Re: группа") -> uuid.UUID:
    from hospitality.modules.sales.mail_feed import SUBJECT_COLUMN, seal

    message_id = uuid.uuid4()
    async with session_scope() as session:
        session.add(
            SalesMessage(
                id=message_id,
                inquiry_id=inquiry_id,
                department=sales_api.SalesDepartment.ROOMS,
                channel=MessageChannel.MAIL,
                direction=MessageDirection.IN,
                mailbox="sales@hotel.test",
                external_id=f"<{message_id}@company.test>",
                from_address="anna@romashka.kz",
                subject_ciphertext=seal(subject, message_id, SUBJECT_COLUMN),
                occurred_at=utc_now(),
            )
        )
    return message_id


async def test_note_with_promise_becomes_task_and_timeline_has_every_part(hotel: Hotel) -> None:
    client_id, contact_id = await client_with_contact(hotel)
    inquiry = await create(hotel, rooms_inquiry(20, client_id=client_id), hotel.group_manager)
    actor = hotel.group_manager
    tomorrow = hotel_today() + timedelta(days=1)
    with tenant_context(hotel.tenant_id):
        recorded = await sales_api.record_note(
            actor,
            inquiry.id,
            note(
                contact_id=contact_id,
                promise=PROMISE,
                promise_due_on=tomorrow,
                promise_due_time=time(11, 0),
            ),
        )
        assert (recorded.about, recorded.promise, recorded.contact_id) == (
            ABOUT,
            PROMISE,
            contact_id,
        )
        async with session_scope() as session:
            task = await session.get(SalesTask, recorded.promise_task_id)
            raw = await session.get(SalesNote, recorded.id)
        assert task is not None and raw is not None
        assert (task.text, task.assignee_user_id, task.inquiry_id) == (
            PROMISE,
            actor.user_id,
            inquiry.id,
        )
        assert task.due_at.astimezone(hotel_tz()).time() == time(11, 0)
        assert raw.about_ciphertext is not None and ABOUT.encode() not in raw.about_ciphertext

        await sales_api.change_inquiry_status(
            actor, inquiry.id, sales_api.StatusChange(status=sales_api.InquiryStatus.IN_WORK)
        )
        await sales_api.save_quote_draft(actor, inquiry.id, quote_draft(20))
        await add_letter(inquiry.id)
        async with session_scope() as session:
            session.add(
                SalesReceipt(
                    inquiry_id=inquiry.id,
                    direction=ReceiptDirection.IN,
                    source=ReceiptSource.MANUAL,
                    received_on=hotel_today(),
                    amount=Decimal("100000.00"),
                    created_by_user_id=actor.user_id,
                )
            )
            session.add(
                SalesRoomingVersion(
                    inquiry_id=inquiry.id,
                    version=1,
                    content_hash="a" * 64,
                    rows_count=30,
                    rooms_count=20,
                    created_by_user_id=actor.user_id,
                )
            )
            session.add(
                SalesSheet(
                    inquiry_id=inquiry.id,
                    version=1,
                    arrival_date=tomorrow,
                    departure_date=tomorrow + timedelta(days=2),
                    guests=30,
                    rooms=[{"room_type": "Стандарт", "rooms": 20}],
                    services=["reception"],
                    sent_by_user_id=actor.user_id,
                )
            )
        timeline = await sales_api.inquiry_timeline(actor, inquiry.id)

    kinds = [entry.kind for entry in timeline.entries]
    assert {
        K.RECEIVED,
        K.NOTE,
        K.TASK,
        K.STATUS,
        K.QUOTE,
        K.LETTER,
        K.RECEIPT,
        K.ROOMING,
        K.SHEET,
    } <= set(kinds)
    assert kinds[-1] is K.RECEIVED  # новые сверху, запрос записан — первым по времени
    status = next(e for e in timeline.entries if e.kind is K.STATUS)
    assert (status.from_status, status.to_status, status.user_id) == (
        sales_api.InquiryStatus.NEW,
        sales_api.InquiryStatus.IN_WORK,
        actor.user_id,
    )
    letter = next(e for e in timeline.entries if e.kind is K.LETTER)
    assert (letter.text, letter.direction) == ("Re: группа", MessageDirection.IN)
    noted = next(e for e in timeline.entries if e.kind is K.NOTE)
    assert noted.note is not None and noted.note.promise == PROMISE
    rooming = next(e for e in timeline.entries if e.kind is K.ROOMING)
    assert (rooming.version, rooming.rows_count) == (1, 30)


def hotel_tz() -> Any:
    from zoneinfo import ZoneInfo

    from hospitality.modules.sales.tests.conftest import TIMEZONE

    return ZoneInfo(TIMEZONE)


async def test_note_checks_and_rights(hotel: Hotel) -> None:
    client_id, contact_id = await client_with_contact(hotel)
    other_client, other_contact = await client_with_contact(hotel, "ТОО Василёк")
    inquiry = await create(hotel, rooms_inquiry(5, client_id=client_id))
    with tenant_context(hotel.tenant_id):
        later = datetime.now(hotel_tz()) + timedelta(hours=2)
        future = note(happened_on=later.date(), happened_time=later.time())
        assert await code(sales_api.record_note(hotel.rooms, inquiry.id, future)) == (
            "ERR-PLATFORM-002"
        )
        past_promise = note(promise=PROMISE, promise_due_on=hotel_today() - timedelta(days=1))
        assert await code(sales_api.record_note(hotel.rooms, inquiry.id, past_promise)) == (
            "ERR-SALES-007"
        )
        stranger = note(contact_id=other_contact)
        assert await code(sales_api.record_note(hotel.rooms, inquiry.id, stranger)) == (
            "ERR-PLATFORM-002"
        )
        for actor in (hotel.viewer, hotel.accountant):
            assert await code(sales_api.record_note(actor, inquiry.id, note())) == "ERR-SALES-006"
            assert await code(sales_api.inquiry_timeline(actor, inquiry.id)) == "ERR-SALES-006"
        assert await code(sales_api.inquiry_timeline(hotel.events, inquiry.id)) == (
            "ERR-SALES-001"
        )
        past = await sales_api.record_note(
            hotel.rooms, inquiry.id, note(happened_on=hotel_today() - timedelta(days=2))
        )
        assert past.happened_at.astimezone(hotel_tz()).time() == time(12, 0)
        assert past.promise_task_id is None
        async with session_scope() as session:
            await scrub_inquiries(session, [inquiry.id], utc_now())
        assert await code(sales_api.record_note(hotel.rooms, inquiry.id, note())) == (
            "ERR-SALES-002"
        )
    with pytest.raises(ValueError, match="promise"):
        note(promise_due_on=date.today())
    del other_client


async def test_notes_go_with_feed_and_with_person_erasure(hotel: Hotel) -> None:
    client_id, contact_id = await client_with_contact(hotel)
    first = await create(hotel, rooms_inquiry(5, client_id=client_id))
    second = await create(hotel, rooms_inquiry(5))
    with tenant_context(hotel.tenant_id):
        by_contact = await sales_api.record_note(
            hotel.rooms, first.id, note(contact_id=contact_id, about="Перезвонить")
        )
        by_text = await sales_api.record_note(
            hotel.rooms,
            second.id,
            note(with_whom="Анна Иванова", about="Звонила с номера 8 701 555 11 22"),
        )
        untouched = await sales_api.record_note(hotel.rooms, second.id, note(about="Про цены"))
        found = await sales_api.find_person(sales_api.PersonQuery(email="anna@romashka.kz"))
        assert {item.id for item in found.notes} == {by_contact.id}
        found = await sales_api.find_person(sales_api.PersonQuery(phone="+77015551122"))
        assert {item.id for item in found.notes} == {by_contact.id, by_text.id}
        done = await sales_api.erase_person(
            sales_api.PersonQuery(phone="+77015551122"), confirm=found.total
        )
        assert done.notes_anonymized == 2
        async with session_scope() as session:
            rows = {
                row.id: row
                for row in await session.scalars(
                    select(SalesNote).where(SalesNote.inquiry_id.in_([first.id, second.id]))
                )
            }
        assert rows[by_contact.id].about_ciphertext is None
        assert rows[by_contact.id].contact_id is None
        assert rows[by_text.id].with_whom_ciphertext is None
        assert rows[untouched.id].about_ciphertext is not None
        again = await sales_api.find_person(sales_api.PersonQuery(phone="+77015551122"))
        assert again.notes == []

        async with session_scope() as session:
            assert await scrub_inquiries(session, [second.id], utc_now()) == 1
        timeline = await sales_api.inquiry_timeline(hotel.rooms, second.id)
        notes = [e.note for e in timeline.entries if e.note is not None]
        assert notes and all(n.anonymized and n.about is None for n in notes)


def _inquiry_tables() -> set[str]:
    """Таблицы с внешним ключом на запрос — по метаданным, а не по списку в коде."""
    return {
        table.name
        for table in Base.metadata.tables.values()
        for column in table.columns
        for key in column.foreign_keys
        if key.column.table.name == SalesInquiry.__tablename__
    }


def test_timeline_names_every_table_that_points_to_an_inquiry() -> None:
    named = set(sales_api.IN_TIMELINE) | set(sales_api.NOT_IN_TIMELINE)
    assert _inquiry_tables() - named == set()
    assert not set(sales_api.IN_TIMELINE) & set(sales_api.NOT_IN_TIMELINE)


async def test_status_journal_without_previous_history(hotel: Hotel) -> None:
    """Запрос до миграции 0122 смен статуса не имеет — лента без них, но с остальным."""
    inquiry = await create(hotel, rooms_inquiry(5))
    with tenant_context(hotel.tenant_id):
        timeline = await sales_api.inquiry_timeline(hotel.rooms, inquiry.id)
        assert [e.kind for e in timeline.entries] == [K.RECEIVED]
        await sales_api.change_inquiry_status(
            hotel.rooms,
            inquiry.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="price"),
        )
        timeline = await sales_api.inquiry_timeline(hotel.rooms, inquiry.id)
    lost = timeline.entries[0]
    assert (lost.kind, lost.to_status, lost.lost_reason) == (
        K.STATUS,
        sales_api.InquiryStatus.LOST,
        "price",
    )
    assert lost.at <= datetime.now(UTC)
