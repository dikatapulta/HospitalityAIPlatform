"""«Стереть данные человека» (spec 0108 §5): поиск по почте, телефону и имени, подтверждение
числом, обезличивание частного заказчика и его запросов, команда суперадмина."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.client_models import SalesContact
from hospitality.modules.sales.tests.conftest import Hotel, create, rooms_inquiry
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from hospitality.tools import sales_erase_person


async def _client(hotel: Hotel, kind: str, name: str, email: str, phone: str) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate.model_validate({"kind": kind, "name": name}),
        )
        await sales_api.add_contact(
            hotel.rooms,
            client.id,
            sales_api.ContactInput(
                full_name=name if kind == "private" else "Пётр Сидоров", email=email, phone=phone
            ),
        )
    return client.id


async def test_person_is_found_by_any_key_and_erased_after_confirmation(hotel: Hotel) -> None:
    person = await _client(
        hotel, "private", "Иван  Петров", "Ivan@Example.kz", "+7 (701) 555-11-22"
    )
    company = await _client(hotel, "company", "ТОО Ромашка", "petr@example.kz", "+77015550000")
    own = await create(hotel, rooms_inquiry(client_id=person))
    paid = await create(hotel, rooms_inquiry(client_id=company, payer_client_id=person))
    theirs = await create(hotel, rooms_inquiry(client_id=company))
    query = sales_api.PersonQuery(phone="87015551122")  # другой формат того же номера

    with tenant_context(hotel.tenant_id):
        assert (
            await sales_api.find_person(sales_api.PersonQuery(email="ivan@example.kz"))
        ).total == 2
        assert (await sales_api.find_person(sales_api.PersonQuery(name="иван петров"))).total == 2
        found = await sales_api.find_person(query)
        assert [item.id for item in found.clients] == [person]
        assert set(found.inquiry_ids) == {own.id, paid.id}

        with pytest.raises(AppError) as mismatch:
            await sales_api.erase_person(sales_api.PersonQuery(phone="77015551122"), confirm=1)
        assert mismatch.value.code == sales_api.ERR_SALES_INVALID_TRANSITION

        done = await sales_api.erase_person(sales_api.PersonQuery(phone="77015551122"), confirm=2)
        assert (done.clients_anonymized, done.inquiries_anonymized) == (1, 2)
        client = await sales_api.get_client(hotel.rooms, person)
        assert client.name == sales_api.SCRUBBED_CLIENT_NAME
        assert (await sales_api.get_inquiry(hotel.rooms, own.id)).summary == (
            sales_api.SCRUBBED_SUMMARY
        )
        kept = await sales_api.get_inquiry(hotel.rooms, theirs.id)
        assert kept.summary == "Группа на конференцию"
        async with session_scope() as session:
            names = set(await session.scalars(select(SalesContact.full_name)))
        assert names == {"Пётр Сидоров"}

        again = await sales_api.erase_person(sales_api.PersonQuery(phone="77015551122"), confirm=0)
        assert again == sales_api.ErasedPerson(
            contacts_deleted=0,
            clients_anonymized=0,
            inquiries_anonymized=0,
            receipts_anonymized=0,
            messages_anonymized=0,
            tasks_scrubbed=0,
        )


async def test_company_contact_is_deleted_and_the_deal_stays(hotel: Hotel) -> None:
    company = await _client(hotel, "company", "ТОО Ромашка", "petr@example.kz", "+77015550000")
    inquiry = await create(hotel, rooms_inquiry(client_id=company))
    with tenant_context(hotel.tenant_id):
        done = await sales_api.erase_person(
            sales_api.PersonQuery(email="PETR@example.kz "), confirm=1
        )
        assert (done.contacts_deleted, done.clients_anonymized, done.inquiries_anonymized) == (
            1,
            0,
            0,
        )
        assert (await sales_api.get_client(hotel.rooms, company)).name == "ТОО Ромашка"
        assert (await sales_api.get_inquiry(hotel.rooms, inquiry.id)).summary == (
            "Группа на конференцию"
        )


def test_query_needs_a_key() -> None:
    with pytest.raises(ValueError, match="required"):
        sales_api.PersonQuery(email="  ")
    with pytest.raises(ValueError, match="pattern"):
        sales_api.PersonQuery(iin="12345")
    with pytest.raises(ValueError, match="digits"):
        sales_api.PersonQuery(phone="12-34")


async def test_command_shows_then_erases(hotel: Hotel, capsys: pytest.CaptureFixture[str]) -> None:
    await _client(hotel, "company", "ТОО Ромашка", "petr@example.kz", "+77015550000")
    base = ["--tenant-slug", "hotel-sales", "--email", "petr@example.kz"]

    lines = await sales_erase_person._run(sales_erase_person._build_parser().parse_args(base))
    assert lines[0] == "Найдено записей: 1."
    assert "Пётр Сидоров" in lines[1] and lines[-1].endswith("--confirm 1.")

    lines = await sales_erase_person._run(
        sales_erase_person._build_parser().parse_args([*base, "--confirm", "1"])
    )
    assert lines == [
        "Удалено контактов: 1; обезличено частных заказчиков: 0, запросов: 0, поступлений: 0, "
        "писем: 0, текстов задач: 0, строк списков гостей: 0, записей разговоров: 0."
    ]
    with pytest.raises(sales_erase_person.EraseError):
        await sales_erase_person._run(
            sales_erase_person._build_parser().parse_args(["--tenant-slug", "nope", "--name", "x"])
        )


def test_command_refuses_an_empty_query(capsys: pytest.CaptureFixture[str]) -> None:
    assert sales_erase_person.main(["--tenant-slug", "hotel-sales", "--email", " "]) == 1
    assert "Запрос не принят" in capsys.readouterr().err
