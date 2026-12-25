"""Сроки хранения «Продаж» по виду данных (spec 0108 §5): своя точка отсчёта у каждого вида,
обезличивание вместо удаления сделки, витрина — срок её политики, повтор — нули (P-8)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.client_models import (
    SalesClient,
    SalesClientRequisites,
    SalesContact,
)
from hospitality.modules.sales.models import SalesHandover, SalesInquiry, SalesSubstitution
from hospitality.modules.sales.money_models import ReceiptDirection, ReceiptSource, SalesReceipt
from hospitality.modules.sales.task_models import SalesTarget
from hospitality.modules.sales.tests.conftest import (
    TIMEZONE,
    Hotel,
    create,
    hotel_today,
    rooms_inquiry,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context

LOST = sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="other")
CLOSED = sales_api.StatusChange(status=sales_api.InquiryStatus.CLOSED)


async def _set(hotel: Hotel, model: Any, row_id: uuid.UUID, **values: Any) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(model).where(model.id == row_id).values(**values))


async def _get(hotel: Hotel, model: Any, row_id: uuid.UUID) -> Any:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await session.get(model, row_id)


async def _run(hotel: Hotel) -> sales_api.SalesRetention:
    with tenant_context(hotel.tenant_id):
        return await sales_api.enforce_sales_retention(utc_now())


async def _client(
    hotel: Hotel, kind: str = "company", *, name: str = "ТОО Ромашка"
) -> tuple[uuid.UUID, uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate.model_validate(
                {
                    "kind": kind,
                    "name": name,
                    "bin_iin": "123456789012",
                    "remember": "Любит номера с видом на горы",
                }
            ),
        )
        contact = await sales_api.add_contact(
            hotel.rooms,
            client.id,
            sales_api.ContactInput(
                full_name="Айгерим Сапарова", email="a.saparova@example.kz", phone="+7 701 111 2233"
            ),
        )
    return client.id, contact.id


async def _closed(
    hotel: Hotel, days_ago: int, change: sales_api.StatusChange = LOST, **fields: Any
) -> uuid.UUID:
    inquiry = await create(hotel, rooms_inquiry(**fields))
    with tenant_context(hotel.tenant_id):
        await sales_api.assign_inquiry_manager(
            hotel.rooms_head, inquiry.id, hotel.rooms.user_id, note="Звонить после обеда"
        )
        if change.status is sales_api.InquiryStatus.CLOSED:
            await sales_api.change_inquiry_status(
                hotel.rooms,
                inquiry.id,
                sales_api.StatusChange(status=sales_api.InquiryStatus.IN_WORK),
            )
            await sales_api.change_inquiry_status(
                hotel.rooms,
                inquiry.id,
                sales_api.StatusChange(status=sales_api.InquiryStatus.CONFIRMED),
            )
        await sales_api.change_inquiry_status(hotel.rooms, inquiry.id, change)
    await _set(hotel, SalesInquiry, inquiry.id, closed_at=utc_now() - timedelta(days=days_ago))
    return inquiry.id


async def _notes(hotel: Hotel, inquiry_id: uuid.UUID) -> list[bytes | None]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return list(
                await session.scalars(
                    select(SalesHandover.note_ciphertext).where(
                        SalesHandover.inquiry_id == inquiry_id
                    )
                )
            )


async def test_lost_inquiry_feed_goes_after_a_year_and_repeat_is_empty(hotel: Hotel) -> None:
    client_id, contact_id = await _client(hotel)
    fresh = await _closed(hotel, 364, client_id=client_id, contact_id=contact_id)
    old = await _closed(hotel, 366, client_id=client_id, contact_id=contact_id)

    first = await _run(hotel)
    second = await _run(hotel)

    assert first.inquiries_anonymized == 1
    assert second == sales_api.SalesRetention(0, 0, 0, 0, 0, 0, 0)
    scrubbed = await _get(hotel, SalesInquiry, old)
    assert scrubbed.summary == sales_api.SCRUBBED_SUMMARY
    assert scrubbed.contact_id is None and scrubbed.anonymized_at is not None
    assert scrubbed.rooms_count == 20 and scrubbed.client_id == client_id  # сделка для отчётов
    assert await _notes(hotel, old) == [None]
    kept = await _get(hotel, SalesInquiry, fresh)
    assert kept.summary == "Группа на конференцию" and kept.contact_id == contact_id
    assert await _notes(hotel, fresh) != [None]


async def test_feed_of_a_deal_lives_the_client_term(hotel: Hotel) -> None:
    deal = await _closed(hotel, 400, CLOSED)
    assert (await _run(hotel)).inquiries_anonymized == 0
    await _set(hotel, SalesInquiry, deal, closed_at=utc_now() - timedelta(days=1096))
    assert (await _run(hotel)).inquiries_anonymized == 1
    assert (await _get(hotel, SalesInquiry, deal)).summary == sales_api.SCRUBBED_SUMMARY


async def test_open_inquiry_feed_is_kept(hotel: Hotel) -> None:
    inquiry = await create(hotel, rooms_inquiry())
    await _set(hotel, SalesInquiry, inquiry.id, received_at=utc_now() - timedelta(days=2000))
    assert (await _run(hotel)).inquiries_anonymized == 0


async def test_client_term_counts_from_the_last_closed_inquiry_in_any_role(hotel: Hotel) -> None:
    company, company_contact = await _client(hotel)
    person, _ = await _client(hotel, "private", name="Иван Петров")
    with tenant_context(hotel.tenant_id):
        await sales_api.set_client_requisites(
            hotel.rooms,
            person,
            sales_api.RequisitesInput(
                legal_address="Алматы", iik="KZ123456789012345678", bik="HSBKKZKX", bank_name="Банк"
            ),
        )
    long_ago = utc_now() - timedelta(days=1200)
    for client_id in (company, person):
        await _set(hotel, SalesClient, client_id, created_at=long_ago, updated_at=long_ago)
    await _set(hotel, SalesContact, company_contact, created_at=long_ago)
    # Частный заказчик — плательщик сделки компании, закрытой 1100 дней назад.
    await _closed(hotel, 1100, client_id=company, payer_client_id=person)
    open_one = await create(hotel, rooms_inquiry(client_id=company))

    first = await _run(hotel)
    # Открытый запрос держит компанию, но не плательщика закрытой сделки.
    assert (first.clients_anonymized, first.contacts_deleted) == (1, 0)
    assert (await _get(hotel, SalesClient, person)).anonymized_at is not None

    await _set(hotel, SalesInquiry, open_one.id, status="lost", lost_reason="other")
    await _set(hotel, SalesInquiry, open_one.id, closed_at=long_ago, updated_at=long_ago)
    result = await _run(hotel)

    assert (result.clients_anonymized, result.contacts_deleted) == (0, 1)
    kept = await _get(hotel, SalesClient, company)
    assert (kept.name, kept.bin_iin, kept.remember_ciphertext) == (
        "ТОО Ромашка",
        "123456789012",
        None,
    )
    gone = await _get(hotel, SalesClient, person)
    assert (gone.name, gone.bin_iin, gone.remember_ciphertext) == (
        sales_api.SCRUBBED_CLIENT_NAME,
        None,
        None,
    )
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(SalesClientRequisites.id)) is None
            assert await session.get(SalesContact, company_contact) is None
    assert await _run(hotel) == sales_api.SalesRetention(0, 0, 0, 0, 0, 0, 0)


async def test_anonymized_private_client_taken_again_is_anonymized_again(hotel: Hotel) -> None:
    """Обезличенную карточку частного заказчика взяли снова и вписали имя, ИИН и реквизиты —
    их убирает следующий срок, а поиск человека находит (docs/later, PR #1638)."""
    person, _ = await _client(hotel, "private", name="Иван Петров")
    long_ago = utc_now() - timedelta(days=1200)
    await _set(hotel, SalesClient, person, created_at=long_ago, updated_at=long_ago)
    assert (await _run(hotel)).clients_anonymized == 1

    with tenant_context(hotel.tenant_id):
        await sales_api.update_client(
            hotel.rooms,
            person,
            sales_api.ClientUpdate(name="Иван Петров", bin_iin="123456789012"),
        )
        await sales_api.set_client_requisites(
            hotel.rooms,
            person,
            sales_api.RequisitesInput(
                legal_address="Алматы", iik="KZ123456789012345678", bik="HSBKKZKX", bank_name="Банк"
            ),
        )
        found = await sales_api.find_person(sales_api.PersonQuery(iin="123456789012"))
    assert [client.id for client in found.clients] == [person]
    await _set(hotel, SalesClient, person, updated_at=long_ago)

    assert (await _run(hotel)).clients_anonymized == 1
    gone = await _get(hotel, SalesClient, person)
    assert (gone.name, gone.bin_iin) == (sales_api.SCRUBBED_CLIENT_NAME, None)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(SalesClientRequisites.id)) is None


async def test_showroom_inquiry_goes_after_the_policy_term_even_open(hotel: Hotel) -> None:
    long_known, known_contact = await _client(hotel)
    old = utc_now() - timedelta(days=500)
    await _set(hotel, SalesClient, long_known, created_at=old)
    await _set(hotel, SalesContact, known_contact, created_at=old)
    visitor, visitor_contact = await _client(hotel, "private", name="Посетитель Витрины")
    received = utc_now() - timedelta(days=366)
    for contact_id, client_id in ((known_contact, long_known), (visitor_contact, visitor)):
        inquiry = await create(
            hotel,
            rooms_inquiry(
                client_id=client_id, contact_id=contact_id, showroom_request_id=uuid.uuid4()
            ),
        )
        await _set(hotel, SalesInquiry, inquiry.id, received_at=received)
    await _set(hotel, SalesClient, visitor, created_at=received + timedelta(minutes=5))
    await _set(hotel, SalesContact, visitor_contact, created_at=received + timedelta(minutes=5))

    result = await _run(hotel)

    assert (result.inquiries_anonymized, result.clients_anonymized) == (2, 1)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.get(SalesContact, known_contact) is not None  # прежний клиент
            assert await session.get(SalesContact, visitor_contact) is None
    assert (await _get(hotel, SalesClient, visitor)).name == sales_api.SCRUBBED_CLIENT_NAME
    assert (await _get(hotel, SalesClient, long_known)).name == "ТОО Ромашка"


async def test_substitution_goes_a_year_after_its_last_day(hotel: Hotel) -> None:
    today = utc_now().date()
    with tenant_context(hotel.tenant_id):
        old = await sales_api.set_substitution(
            hotel.rooms_head,
            sales_api.SubstitutionCreate(
                absent_user_id=hotel.rooms_head.user_id,
                deputy_user_id=hotel.rooms.user_id,
                department=sales_api.SalesDepartment.ROOMS,
                starts_on=today,
                ends_on=today + timedelta(days=3),
                permissions=frozenset({sales_api.SalesPermission.WORK}),
            ),
        )
    year_ago = today - timedelta(days=sales_api.SUBSTITUTION_RETENTION_DAYS + 1)
    await _set(hotel, SalesSubstitution, old.id, starts_on=year_ago, ends_on=year_ago)

    assert (await _run(hotel)).substitutions_deleted == 1
    assert await _get(hotel, SalesSubstitution, old.id) is None


async def test_terms_from_a_date_are_counted_in_hotel_days(hotel: Hotel) -> None:
    """Час ночи отеля, в UTC ещё вчера: замещение, поступление без запроса и план месяца уходят
    в первый же день отеля после срока; моложе на день (план — на месяц) остаются (§9, #1761)."""
    plan_from = (hotel_today() - timedelta(days=1095)).replace(day=1)
    today = plan_from + timedelta(days=1095)  # срок плана кончился сегодня: 1-е число, 1095 дней
    night = datetime.combine(today, time(1), tzinfo=ZoneInfo(TIMEZONE))
    author = hotel.rooms_head.user_id
    rooms = sales_api.SalesDepartment.ROOMS
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            for day in (today - timedelta(days=366), today - timedelta(days=365)):
                session.add(
                    SalesSubstitution(
                        absent_user_id=author,
                        deputy_user_id=hotel.rooms.user_id,
                        department=rooms,
                        permissions=["work"],
                        starts_on=day,
                        ends_on=day,
                        created_by_user_id=author,
                    )
                )
                session.add(
                    SalesReceipt(
                        direction=ReceiptDirection.IN,
                        source=ReceiptSource.MANUAL,
                        received_on=day,
                        amount=Decimal(1_000),
                        payer_name="Пётр Сидоров",
                    )
                )
            for month in ((plan_from - timedelta(days=1)).replace(day=1), plan_from):
                session.add(
                    SalesTarget(
                        user_id=hotel.rooms.user_id,
                        department=rooms,
                        month=month,
                        amount=Decimal(1_000),
                        created_by_user_id=author,
                    )
                )
        done = await sales_api.enforce_sales_retention(night.astimezone(UTC))
        async with session_scope() as session:
            substitutions = list(await session.scalars(select(SalesSubstitution.ends_on)))
            named = select(SalesReceipt.received_on).where(SalesReceipt.payer_name.is_not(None))
            receipts = list(await session.scalars(named))
            targets = list(await session.scalars(select(SalesTarget.month)))
    assert (done.substitutions_deleted, done.receipts_anonymized, done.targets_deleted) == (1, 1, 1)
    assert substitutions == receipts == [today - timedelta(days=365)]
    assert targets == [plan_from]


async def test_other_hotel_is_not_touched(hotel: Hotel) -> None:
    from hospitality.modules.sales.tests.conftest import make_hotel

    other = await make_hotel("hotel-other")
    theirs = await _closed(other, 400)
    await _closed(hotel, 400)

    assert (await _run(hotel)).inquiries_anonymized == 1
    assert (await _get(other, SalesInquiry, theirs)).anonymized_at is None
