"""Листы для 1С из «Продаж» (spec 0100 §5, spec 0108 §3): «Данные счёта» по принятой версии
и плательщику, сбор — суммой; «Строки для акта» по списку гостей после выезда; права,
журнал выгрузок, отказы ERR-SALES-080 / 081 без имён в тексте.

F811 отключён на файл: фикстура-параметр называется как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
from collections.abc import Awaitable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Protocol

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.accounting_lines import compose_sale_lines
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    create,
    hotel_today,
    quote_draft,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_quotes import letterhead  # noqa: F401  (фикстура)
from hospitality.modules.sales.tests.test_rooming import _csv, _d
from hospitality.platform.staff_actions import StaffAction, list_actor_actions
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.accounting.sales import InvoiceRequest, SaleLines
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_accounting  # noqa: F401  (фикстура)

D = Decimal
REQUISITES = sales_api.RequisitesInput(
    legal_address="г. Алматы, пр. Абая, 10",
    iik="KZ86125KZT5004100100",
    bik="HSBKKZKX",
    bank_name="Банк",
)
YES = sales_api.QuoteAnswer(accepted=True, basis="Письмо клиента")


class FakeAccounting(Protocol):
    """Что тест видит у Fake-адаптера фикстуры: модуль не импортирует `integrations/`."""

    @property
    def invoices(self) -> list[InvoiceRequest]: ...
    @property
    def sale_lines(self) -> list[SaleLines]: ...


async def code(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as caught:
        await call
    assert "Иванов" not in caught.value.message and "KZ86" not in caught.value.message
    return caught.value.code


def _lines(check_in: date, *, comp: int = 0) -> list[dict[str, Any]]:
    out = check_in + timedelta(days=3)
    return [
        {
            "kind": "room",
            "room_type": "Стандарт",
            "rooms": 2,
            "comp_rooms": comp,
            "check_in": check_in,
            "check_out": out,
            "price": "25000",
            "included": "завтрак",
        },
        {
            "kind": "room",
            "room_type": "Люкс",
            "rooms": 1,
            "check_in": check_in,
            "check_out": out,
            "price": "60000",
        },
        {
            "kind": "event",
            "event_kind": "rent",
            "title": "Зал «Алтай»",
            "quantity": "1",
            "price": "80000",
        },
        {
            "kind": "event",
            "event_kind": "service_charge",
            "title": "Сервисный сбор",
            "quantity": "1",
            "price": "10",
        },
    ]


async def _accepted(
    hotel: Hotel, *, payer: bool = True, verify: bool = True, comp: int = 0
) -> tuple[sales_api.InquiryRead, sales_api.QuoteRead]:
    """Группа: заказчик и отдельный плательщик с реквизитами, версия принята клиентом."""
    check_in = hotel_today() + timedelta(days=20)
    customer = await sales_api.create_client(
        hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Арман")
    )
    payer_client = await sales_api.create_client(
        hotel.rooms,
        sales_api.ClientCreate(
            kind=sales_api.ClientKind.COMPANY, name="ТОО Плательщик", bin_iin="040140000385"
        ),
    )
    if payer:
        await sales_api.set_client_requisites(hotel.rooms, payer_client.id, REQUISITES)
        await sales_api.add_agreement(
            hotel.rooms,
            payer_client.id,
            sales_api.AgreementInput(
                number="12", valid_from=check_in - timedelta(days=60), valid_to=check_in
            ),
        )
    if verify and payer:
        await sales_api.verify_client_requisites(hotel.accountant, payer_client.id)
    group = await create(
        hotel,
        rooms_inquiry(12, days_ahead=20, client_id=customer.id, payer_client_id=payer_client.id),
    )
    draft = sales_api.QuoteDraftInput.model_validate({"lines": _lines(check_in, comp=comp)})
    quote = await sales_api.save_quote_draft(hotel.rooms, group.id, draft)
    await sales_api.submit_quote(hotel.rooms, quote.id)
    await sales_api.approve_quote(hotel.rooms_head, quote.id, sales_api.QuoteApproval())
    await sales_api.mark_availability_checked(hotel.rooms, group.id)
    await sales_api.send_quote(hotel.rooms, quote.id)
    accepted = await sales_api.mark_quote_answer(hotel.rooms, quote.id, YES)
    return group, accepted


async def test_invoice_data_from_accepted_version_and_payer(
    letterhead: Hotel, fake_accounting: FakeAccounting
) -> None:
    hotel = letterhead
    with tenant_context(hotel.tenant_id):
        group, quote = await _accepted(hotel)
        exported = await sales_api.export_invoice_data(hotel.accountant, quote.id)
        again = await sales_api.export_invoice_data(hotel.rooms, quote.id)

    invoice = fake_accounting.invoices[0]
    assert exported.content == again.content
    assert json.loads(exported.content)["reference"] == f"КП П-{group.number}/1"
    assert (invoice.payer.company_name, invoice.payer.bin_iin) == ("ТОО Плательщик", "040140000385")
    assert (invoice.customer, invoice.recipient) == ("ТОО Арман", "ТОО Арман")
    assert invoice.contract.startswith("№ 12, действует с ")
    assert invoice.composed_on == hotel_today()
    room, suite, hall, charge = invoice.lines
    assert (room.service, room.unit, room.quantity, room.price) == (
        "Проживание, Стандарт, завтрак",
        "ночь",
        D(6),
        D("25000.00"),
    )
    assert (room.period_from, room.amount, suite.amount) == (
        quote.lines[0].check_in,
        D("150000.00"),
        D("180000.00"),
    )
    assert (hall.service, hall.unit, hall.amount) == ("Зал «Алтай»", "усл.", D("80000.00"))
    # Сбор — суммой (10 % от 410 000), процент — в названии, а не в колонке «Цена» (#1719).
    assert (charge.service, charge.quantity, charge.price, charge.amount) == (
        "Сервисный сбор (10 %)",
        D(1),
        D("41000.00"),
        D("41000.00"),
    )
    assert invoice.total == quote.total == D("451000.00")


async def test_invoice_data_refusals_and_rights(
    letterhead: Hotel, fake_accounting: FakeAccounting
) -> None:
    hotel = letterhead
    with tenant_context(hotel.tenant_id):
        group, quote = await _accepted(hotel, verify=False)
        unverified = await code(sales_api.export_invoice_data(hotel.rooms, quote.id))
        state = await sales_api.accounting_state(hotel.rooms, group.id)
        viewer = await code(sales_api.export_invoice_data(hotel.viewer, quote.id))
        events = await code(sales_api.export_invoice_data(hotel.events, quote.id))
        assert await sales_api.accounting_state(hotel.viewer, group.id) is None
        draft = await create(hotel, rooms_inquiry(2))
        version = await sales_api.save_quote_draft(hotel.rooms, draft.id, quote_draft(2))
        not_accepted = await code(sales_api.export_invoice_data(hotel.rooms, version.id))
        bare, bare_quote = await _accepted(hotel, payer=False)
        no_requisites = await code(sales_api.export_invoice_data(hotel.rooms, bare_quote.id))

    assert unverified == no_requisites == not_accepted == sales_api.ERR_SALES_INVOICE_REFUSED
    assert state is not None and state.invoice_problem is sales_api.InvoiceProblem.UNVERIFIED
    assert (viewer, events) == (sales_api.ERR_SALES_FORBIDDEN, sales_api.ERR_SALES_NOT_FOUND)
    assert fake_accounting.invoices == []
    del bare


async def test_sale_lines_by_room_after_departure_with_journal(
    letterhead: Hotel, fake_accounting: FakeAccounting, monkeypatch: pytest.MonkeyPatch
) -> None:
    hotel = letterhead
    with tenant_context(hotel.tenant_id):
        group, quote = await _accepted(hotel)
        check_in = quote.lines[0].check_in
        assert check_in is not None
        out = check_in + timedelta(days=3)
        await sales_api.upload_rooming(
            hotel.rooms,
            group.id,
            _csv(
                f"Иванов;Иван;Стандарт;{_d(check_in)};{_d(out)};Петров Пётр;",
                f"Петров;Пётр;Стандарт;{_d(check_in)};{_d(out)};;",
                f"Сидорова;Анна;Стандарт;{_d(check_in + timedelta(days=1))};{_d(out)};;",
                "Ким;Олег;Люкс;;;;",
            ),
        )
        before = await sales_api.accounting_state(hotel.rooms_head, group.id)
        early = await code(sales_api.export_sale_lines(hotel.rooms_head, group.id))
        monkeypatch.setattr(
            "hospitality.modules.sales.accounting_export.hotel_today", lambda _config: out
        )
        member = await code(sales_api.export_sale_lines(hotel.rooms, group.id))
        after = await sales_api.accounting_state(hotel.rooms_head, group.id)
        exported = await sales_api.export_sale_lines(hotel.rooms_head, group.id)
        journal = await list_actor_actions(
            hotel.rooms_head.user_id,
            frozenset({StaffAction.SALES_EXPORT_GUESTS}),
            since=utc_now() - timedelta(minutes=5),
        )

    assert (
        before is not None and before.sale_lines_problem is sales_api.SaleLinesProblem.NOT_DEPARTED
    )
    assert early == sales_api.ERR_SALES_SALE_LINES_REFUSED
    assert member == sales_api.ERR_SALES_FORBIDDEN  # ФИО гостей файлом — `export_pd`
    assert after is not None and after.sale_lines_problem is None and after.sale_lines_allowed
    sale = fake_accounting.sale_lines[0]
    assert json.loads(exported.content)["reference"] == f"П-{group.number}"
    assert [(line.guest, line.room, line.nights, line.amount) for line in sale.lines] == [
        ("Иванов Иван, Петров Пётр", "", 3, D("75000.00")),
        ("Сидорова Анна", "", 2, D("50000.00")),
        ("Ким Олег", "", 3, D("180000.00")),
    ]
    assert sale.total == D("305000.00") and sale.customer == "ТОО Арман"
    assert [row.rows_count for row in journal] == [3]


async def test_sale_lines_refuse_what_cannot_be_priced(letterhead: Hotel) -> None:
    hotel = letterhead
    with tenant_context(hotel.tenant_id):
        group, quote = await _accepted(hotel, comp=1)
        no_list = await sales_api.accounting_state(hotel.rooms_head, group.id)
    assert no_list is not None
    assert no_list.sale_lines_problem is sales_api.SaleLinesProblem.NOT_DEPARTED
    # Без даты «сегодня»: разбор — та же функция, что у файла.
    assert (
        compose_sale_lines(quote.lines, []).problem is sales_api.SaleLinesProblem.COMP_OR_DISCOUNT
    )


class _Row:
    def __init__(self, line: int, last: str, room_type: str | None, days: tuple[int, int]) -> None:
        start = date(2027, 3, 1)
        self.line, self.last_name, self.first_name = line, last, None
        self.room_type, self.roommate = room_type, None
        self.check_in = start + timedelta(days=days[0])
        self.check_out = start + timedelta(days=days[1])


def test_unmatched_guests_and_too_many_rooms_are_named_by_line() -> None:
    line = sales_api.QuoteLineRead.model_validate(
        {
            "position": 1,
            "kind": "room",
            "room_type": "Стандарт",
            "rooms": 1,
            "comp_rooms": 0,
            "check_in": date(2027, 3, 1),
            "check_out": date(2027, 3, 4),
            "included": None,
            "event_kind": None,
            "title": None,
            "quantity": None,
            "price": D("25000"),
            "discount": D("0"),
            "amount": D("75000"),
        }
    )
    unmatched = compose_sale_lines(
        [line], [_Row(2, "А", "Люкс", (0, 3)), _Row(3, "Б", None, (0, 5))]
    )
    extra = compose_sale_lines(
        [line], [_Row(2, "А", "стандарт", (0, 3)), _Row(3, "Б", None, (1, 3))]
    )
    assert (unmatched.problem, unmatched.lines_off) == (
        sales_api.SaleLinesProblem.UNMATCHED,
        (2, 3),
    )
    assert extra.problem is sales_api.SaleLinesProblem.TOO_MANY_ROOMS
    assert compose_sale_lines([line], []).problem is sales_api.SaleLinesProblem.NO_GUEST_LIST
