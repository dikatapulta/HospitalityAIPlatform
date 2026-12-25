"""«К оплате» и книга Excel (spec 0093 §7, §8, §11): кто видит, что в списке, что в файле."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.book import (
    EXPENSES_SHEET,
    LIMITS_SHEET,
    PURCHASES_SHEET,
    SUMMARY_SHEET,
    TO_PAY_SHEET,
)
from hospitality.modules.budgets.tests.conftest import (
    Hotel,
    configure,
    draft_purchase,
    finish,
    send,
    set_limit,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from hospitality.shared.xlsx import XLSX_CONTENT_TYPE
from tests.test_accounting_port_timesheet import read_book

Outcome = budgets_api.MemoOutcome


def _rows(content: bytes) -> dict[str, list[list[str | Decimal]]]:
    """Листы строками по порядку столбцов; пустая строка листа — пустой список."""
    result = {}
    for name, cells in read_book(content).items():
        by_number: dict[int, dict[str, str | Decimal]] = {}
        for ref, value in cells.items():
            by_number.setdefault(int(ref[1:]), {})[ref[0]] = value
        result[name] = [
            [row[letter] for letter in sorted(row)]
            for row in (by_number.get(number, {}) for number in range(1, max(by_number) + 1))
        ]
    return result


async def _to_pay(hotel: Hotel, staff: StaffContext) -> list[budgets_api.ToPayRow]:
    with tenant_context(hotel.tenant_id):
        return await budgets_api.list_to_pay(staff)


async def _approved(hotel: Hotel, amount: str) -> budgets_api.PurchaseRead:
    memo = await draft_purchase(hotel, amount)
    await send(hotel, memo)
    done = await finish(hotel, memo, Outcome.APPROVED)
    assert done is not None
    return done


async def test_to_pay_lists_approved_until_completed(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await draft_purchase(hotel, "1")
    await send(hotel, await draft_purchase(hotel, "2"))
    refused = await draft_purchase(hotel, "3")
    await send(hotel, refused)
    await finish(hotel, refused, Outcome.NOT_APPROVED)
    first = await _approved(hotel, "100")
    second = await _approved(hotel, "200.50")

    rows = await _to_pay(hotel, hotel.viewer)

    assert [row.purchase_id for row in rows] == [first.id, second.id]
    assert rows[1].remaining == rows[1].amount == Decimal("200.50")
    assert rows[0].memo_number == "СЗ-2027/14" and rows[0].description == "Банные полотенца"
    assert await _to_pay(hotel, hotel.controller) == rows
    # Чужому распорядителю и менеджеру без отметки — ничего.
    assert await _to_pay(hotel, hotel.other_owner) == await _to_pay(hotel, hotel.manager) == []

    with tenant_context(hotel.tenant_id):
        await budgets_api.complete_purchase(hotel.owner, first.id)
    assert [row.purchase_id for row in await _to_pay(hotel, hotel.viewer)] == [second.id]


async def test_book_carries_the_year_as_on_the_screen(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await set_limit(hotel, hotel.kitchen, "70", date(2026, 12, 1))  # прошлый год — своя книга
    await set_limit(hotel, hotel.kitchen, "90", date(2028, 1, 1))  # не начался — ни в какой
    with tenant_context(hotel.tenant_id):
        await budgets_api.transfer(
            hotel.controller,
            budgets_api.TransferInput(
                from_department_id=hotel.kitchen,
                to_department_id=hotel.housekeeping,
                period=date(2027, 5, 1),
                amount=Decimal("200"),
                reason="=1+1",
            ),
        )
    await draft_purchase(hotel, "1")  # черновика в книге нет
    closed = await _approved(hotel, "100")
    await _approved(hotel, "300.50")
    with tenant_context(hotel.tenant_id):
        await budgets_api.complete_purchase(hotel.owner, closed.id)
        assert await budgets_api.export_years(hotel.viewer) == [2027, 2026]
        exported = await budgets_api.export_year(hotel.viewer)
        again = await budgets_api.export_year(hotel.controller, 2027)
        past = await budgets_api.export_year(hotel.viewer, 2026)

    assert exported.filename == "Бюджеты 2027 на 15.05.2027.xlsx"
    assert exported.content_type == XLSX_CONTENT_TYPE
    assert again.content == exported.content
    book = _rows(exported.content)
    assert list(book) == [
        SUMMARY_SHEET,
        PURCHASES_SHEET,
        LIMITS_SHEET,
        TO_PAY_SHEET,
        EXPENSES_SHEET,
    ]
    summary = book[SUMMARY_SHEET]
    assert summary[2][0] == "Составлено 15.05.2027. Числа: с начала года."
    kitchen = ["Кухня", Decimal("800"), Decimal("300.5"), Decimal("100"), Decimal("399.5")]
    assert summary[5] == [*kitchen, Decimal("50")]
    assert [row[0] for row in summary[5:]] == ["Кухня", "Хозслужба"]
    assert [(row[6], row[9]) for row in book[PURCHASES_SHEET][1:]] == [
        (Decimal("100"), "Завершена"),
        (Decimal("300.5"), "Одобрена — ждёт оплаты"),
    ]
    journal = book[LIMITS_SHEET][1:]
    assert [(row[3], row[4]) for row in journal] == [
        ("Лимит", Decimal("1000")),
        ("Перенос в «Хозслужба»", Decimal("-200")),
        ("Перенос из «Кухня»", Decimal("200")),
    ]
    assert journal[1][5] == "=1+1"  # слова контролёра — текст, а не формула
    assert [row[6] for row in book[TO_PAY_SHEET][3:]] == [Decimal("300.5")]

    old = _rows(past.content)
    assert past.filename == "Бюджеты 2026 на 15.05.2027.xlsx"
    assert old[SUMMARY_SHEET][2][0] == "Составлено 15.05.2027. Числа: за 2026 год."
    assert old[SUMMARY_SHEET][5][:2] == ["Кухня", Decimal("70")]
    assert len(old[PURCHASES_SHEET]) == 1


async def test_book_without_carry_over_names_its_period(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, carry_over=False)
    await set_limit(hotel, hotel.kitchen, "10", date(2027, 4, 1))
    await set_limit(hotel, hotel.kitchen, "20")
    with tenant_context(hotel.tenant_id):
        exported = await budgets_api.export_year(hotel.controller)

    summary = _rows(exported.content)[SUMMARY_SHEET]
    assert summary[2][0] == "Составлено 15.05.2027. Числа: май 2027."
    assert summary[5][:2] == ["Кухня", Decimal("20")]


async def test_book_is_for_controller_and_viewer_only(hotel: Hotel) -> None:
    for staff in (hotel.owner, hotel.other_owner, hotel.manager):
        with tenant_context(hotel.tenant_id):
            with pytest.raises(AppError) as book:
                await budgets_api.export_year(staff)
            with pytest.raises(AppError) as years:
                await budgets_api.export_years(staff)
        assert book.value.code == years.value.code == budgets_api.ERR_BUDGET_NOT_FOUND
    for year in (2025, 2028):
        with tenant_context(hotel.tenant_id), pytest.raises(AppError) as empty:
            await budgets_api.export_year(hotel.viewer, year)
        assert empty.value.code == budgets_api.ERR_BUDGET_NOT_FOUND
