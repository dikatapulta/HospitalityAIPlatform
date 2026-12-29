"""«Загрузить оплаты» (spec 0093 §7, §11 «Оплаты»): привязка по номеру записки, повтор файла,
числа с оплатами, закрытие оплаченной, «К оплате», пороги, права и отказ файла.

Файл — CSV Fake-адаптера (`integrations/accounting/fake.py`): разбор порта здесь не
проверяется, его контракт — `tests/test_accounting_port_expenses.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.book import EXPENSES_SHEET, PURCHASES_SHEET
from hospitality.modules.budgets.models import BudgetAlert, ExpenseFact
from hospitality.modules.budgets.tests.conftest import (
    MAY,
    Hotel,
    draft_purchase,
    finish,
    make_hotel,
    numbers,
    send,
    set_limit,
)
from hospitality.modules.budgets.tests.test_to_pay_and_export import _rows
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

HEADER = "external_id,paid_on,amount,counterparty,purpose,department,article"
APPROVED = budgets_api.MemoOutcome.APPROVED


def payments(*lines: str) -> bytes:
    return "\n".join([HEADER, *lines]).encode()


async def upload(hotel: Hotel, data: bytes) -> budgets_api.ExpenseImportResult:
    with tenant_context(hotel.tenant_id):
        return await budgets_api.import_expenses(hotel.controller, data)


async def approved_purchase(hotel: Hotel, amount: str, number: str = "СЗ-2027/14") -> uuid.UUID:
    memo_id = await draft_purchase(hotel, amount)
    await send(hotel, memo_id, number=number)
    await finish(hotel, memo_id, APPROVED)
    return memo_id


async def purchase_state(hotel: Hotel) -> budgets_api.PurchaseState:
    with tenant_context(hotel.tenant_id):
        (row,) = await budgets_api.list_purchases(hotel.controller)
    return row.state


async def test_payment_finds_purchase_and_moves_committed_to_paid(
    hotel: Hotel, fake_accounting: object
) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await approved_purchase(hotel, "600")
    result = await upload(
        hotel, payments("00014,2027-05-10,250.00,ТОО Чистота,Оплата по сз 2027 / 014,,")
    )
    assert (result.added, result.matched, result.to_review, result.closed) == (1, 1, 0, 0)
    kitchen = await numbers(hotel, hotel.kitchen)
    assert (kitchen.committed, kitchen.paid, kitchen.free) == (
        Decimal("350.00"),
        Decimal("250.00"),
        Decimal("400.00"),
    )
    with tenant_context(hotel.tenant_id):
        (row,) = await budgets_api.list_to_pay(hotel.viewer)
    assert row.remaining == Decimal("350.00")
    assert await purchase_state(hotel) is budgets_api.PurchaseState.APPROVED


async def test_repeated_file_changes_nothing(hotel: Hotel, fake_accounting: object) -> None:
    await approved_purchase(hotel, "600")
    data = payments(
        "00014,2027-05-10,250.00,ТОО Чистота,СЗ-2027/14,,",
        "00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,,",
    )
    await upload(hotel, data)
    again = await upload(hotel, data)
    assert (again.in_file, again.added, again.repeated) == (2, 0, 2)
    kitchen = await numbers(hotel, hotel.kitchen)
    assert kitchen.paid == Decimal("250.00")
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(ExpenseFact)) == 2


async def test_lines_of_one_document_are_one_payment(hotel: Hotel, fake_accounting: object) -> None:
    """Расшифровка платежа по статьям — строки одного номера и даты: деньги одни."""
    await approved_purchase(hotel, "600")
    result = await upload(
        hotel,
        payments(
            "00014,2027-05-10,200.00,ТОО Чистота,СЗ-2027/14,,Моющие",
            "00014,2027-05-10,100.00,ТОО Чистота,СЗ-2027/14,,Губки",
            "00016,2027-05-12,50.00,ТОО Чистота,СЗ-2027/14,,",
            "00016,2027-05-12,-50.00,ТОО Чистота,Сторно,,",
        ),
    )
    assert (result.in_file, result.added) == (1, 1)
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("300.00")


async def test_full_payment_closes_purchase_and_leaves_to_pay(
    hotel: Hotel, fake_accounting: object
) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await approved_purchase(hotel, "600")
    result = await upload(hotel, payments("00014,2027-05-10,600.00,ТОО Чистота,СЗ-2027/14,,"))
    assert result.closed == 1
    assert await purchase_state(hotel) is budgets_api.PurchaseState.CLOSED
    with tenant_context(hotel.tenant_id):
        assert await budgets_api.list_to_pay(hotel.controller) == []
    kitchen = await numbers(hotel, hotel.kitchen)
    assert (kitchen.committed, kitchen.paid) == (Decimal("0.00"), Decimal("600.00"))


async def test_closed_by_hand_counts_its_amount_and_overpayment_counts_paid(
    hotel: Hotel, fake_accounting: object
) -> None:
    """Завершённая — не меньше суммы: недоплата не возвращается в «Свободно» (§3)."""
    await set_limit(hotel, hotel.kitchen, "1000")
    await approved_purchase(hotel, "600")
    await upload(hotel, payments("00014,2027-05-10,100.00,ТОО Чистота,СЗ-2027/14,,"))
    with tenant_context(hotel.tenant_id):
        (row,) = await budgets_api.list_purchases(hotel.controller)
        await budgets_api.complete_purchase(hotel.owner, row.id)
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("600.00")
    await upload(hotel, payments("00020,2027-05-20,700.00,ТОО Чистота,СЗ-2027/14,,"))
    kitchen = await numbers(hotel, hotel.kitchen)
    assert (kitchen.committed, kitchen.paid, kitchen.free) == (
        Decimal("0.00"),
        Decimal("800.00"),
        Decimal("200.00"),
    )


async def test_released_purchase_number_waits_for_review(
    hotel: Hotel, fake_accounting: object
) -> None:
    memo_id = await draft_purchase(hotel, "600")
    await send(hotel, memo_id)
    await finish(hotel, memo_id, budgets_api.MemoOutcome.NOT_APPROVED)
    result = await upload(hotel, payments("00014,2027-05-10,600.00,ТОО Чистота,СЗ-2027/14,,"))
    assert (result.matched, result.to_review) == (0, 1)
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("0.00")


async def test_overpayment_on_import_records_threshold(
    hotel: Hotel, fake_accounting: object
) -> None:
    """Загрузка — событие, меняющее числа (§5): переплата прошла порог — строка предупреждения."""
    await set_limit(hotel, hotel.kitchen, "1000")
    await approved_purchase(hotel, "700")
    await upload(hotel, payments("00014,2027-05-10,850.00,ТОО Чистота,СЗ-2027/14,,"))
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            thresholds = await session.scalars(
                select(BudgetAlert.threshold).where(
                    BudgetAlert.department_id == hotel.kitchen, BudgetAlert.period_start == MAY
                )
            )
            assert sorted(thresholds) == [80]


@pytest.mark.parametrize("who", ["viewer", "owner", "manager"])
async def test_only_controller_uploads(hotel: Hotel, fake_accounting: object, who: str) -> None:
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await budgets_api.import_expenses(getattr(hotel, who), payments())
    assert error.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_unreadable_file_names_line_and_writes_nothing(
    hotel: Hotel, fake_accounting: object
) -> None:
    data = payments(
        "00014,2027-05-10,250.00,ТОО Чистота,СЗ-2027/14,,", "00777,вчера,1,ТОО Секрет,,,"
    )
    with pytest.raises(AppError) as error:
        await upload(hotel, data)
    assert error.value.code == budgets_api.ERR_BUDGET_EXPENSES_FILE
    assert error.value.details == [{"problem": "value", "line": 3}]
    assert "Секрет" not in error.value.message
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(ExpenseFact)) == 0


async def test_payments_are_tenant_isolated(hotel: Hotel, fake_accounting: object) -> None:
    other = await make_hotel("hotel-budgets-other")
    await upload(hotel, payments("00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,,"))
    with tenant_context(other.tenant_id):
        reconciliation = await budgets_api.list_reconciliation(other.controller)
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(ExpenseFact)) == 0
    assert reconciliation.unassigned == ()


async def test_book_lists_payments_of_the_year(hotel: Hotel, fake_accounting: object) -> None:
    await approved_purchase(hotel, "600")
    await upload(
        hotel,
        payments(
            "00014,2027-05-10,250.00,ТОО Чистота,=СЗ-2027/14,,",
            "00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,Кухня (учёт),",
            "00009,2026-12-30,5.00,ИП Ахметов,Прошлый год,,",
        ),
    )
    with tenant_context(hotel.tenant_id):
        book = _rows((await budgets_api.export_year(hotel.viewer)).content)
    assert book[EXPENSES_SHEET][1:] == [
        [
            "10.05.2027",
            "00014",
            Decimal("250"),
            "ТОО Чистота",
            "=СЗ-2027/14",
            "СЗ-2027/14",
            "Кухня",
            "Без статьи",
            "По записке",
        ],
        [
            "11.05.2027",
            "00015",
            Decimal("90"),
            "ИП Ахметов",
            "Канцтовары",
            "",
            "",
            "",
            "Ждёт сверки",
        ],
    ]
    (purchase,) = book[PURCHASES_SHEET][1:]
    assert purchase[-2:] == [Decimal("250"), "Оплачена частично"]


async def test_two_uploads_at_once_do_not_double(hotel: Hotel, fake_accounting: object) -> None:
    """Вторая загрузка ждёт незакоммиченную вставку первой и видит её документы своими повторами;
    обе блокируют подразделение закупки — числа и пороги считаются по очереди."""
    await set_limit(hotel, hotel.kitchen, "1000")
    await approved_purchase(hotel, "600")
    data = payments(
        "00014,2027-05-10,250.00,ТОО Чистота,СЗ-2027/14,,",
        "00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,,",
    )
    first, second = await asyncio.gather(upload(hotel, data), upload(hotel, data))
    assert sorted((first.added, second.added)) == [0, 2]
    assert first.repeated + second.repeated == 2
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("250.00")
