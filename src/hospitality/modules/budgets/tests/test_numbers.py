"""Числа подразделения (spec 0093 §3, §11 «Числа»): охват с переносом и без, граница года,
отрицательный остаток, что считается обязательством, процент."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.periods import budget_scope, period_start
from hospitality.modules.budgets.tests.conftest import (
    MAY,
    Hotel,
    configure,
    draft_purchase,
    finish,
    numbers,
    send,
    set_limit,
)
from hospitality.platform.budget_config import BudgetPeriod, BudgetSettings
from hospitality.shared.tenancy import tenant_context


@pytest.mark.parametrize(
    ("period", "expected"),
    [
        (BudgetPeriod.MONTH, date(2027, 5, 1)),
        (BudgetPeriod.QUARTER, date(2027, 4, 1)),
        (BudgetPeriod.YEAR, date(2027, 1, 1)),
    ],
)
def test_period_start(period: BudgetPeriod, expected: date) -> None:
    assert period_start(date(2027, 5, 31), period) == expected


def test_scope_with_and_without_carry_over() -> None:
    today = date(2027, 5, 15)
    carried = budget_scope(today, BudgetSettings(carry_over=True))
    assert (carried.first, carried.current) == (date(2027, 1, 1), MAY)
    alone = budget_scope(today, BudgetSettings(carry_over=False))
    assert (alone.first, alone.current) == (MAY, MAY)
    # Квартал: декабрь — четвёртый квартал, а охват всё равно с 1 января.
    quarter = budget_scope(date(2027, 12, 31), BudgetSettings(period=BudgetPeriod.QUARTER))
    assert (quarter.first, quarter.current) == (date(2027, 1, 1), date(2027, 10, 1))


async def test_carry_over_sums_year_to_date_and_stops_at_new_year(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "100", date(2026, 12, 1))  # прошлый год — нет
    await set_limit(hotel, hotel.kitchen, "200", date(2027, 1, 20))  # январь — да
    await set_limit(hotel, hotel.kitchen, "300", date(2027, 5, 3))  # май — да
    await set_limit(hotel, hotel.kitchen, "400", date(2027, 6, 1))  # июнь ещё не начался

    result = await numbers(hotel, hotel.kitchen)

    assert result.limit == Decimal("500.00")
    assert (result.scope_start, result.period_start) == (date(2027, 1, 1), MAY)


async def test_without_carry_over_only_current_period_counts(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, carry_over=False)
    await set_limit(hotel, hotel.kitchen, "200", date(2027, 4, 1))
    await set_limit(hotel, hotel.kitchen, "300", MAY)

    assert (await numbers(hotel, hotel.kitchen)).limit == Decimal("300.00")


async def test_committed_counts_sent_and_approved_only(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await draft_purchase(hotel, "1")  # черновик — не занят
    pending = await draft_purchase(hotel, "10")
    await send(hotel, pending)
    approved = await draft_purchase(hotel, "100")
    await send(hotel, approved)
    await finish(hotel, approved, budgets_api.MemoOutcome.APPROVED)
    released = await draft_purchase(hotel, "200")
    await send(hotel, released)
    await finish(hotel, released, budgets_api.MemoOutcome.NOT_APPROVED)

    result = await numbers(hotel, hotel.kitchen)

    assert result.committed == Decimal("110.00")
    assert result.paid == Decimal("0.00")
    assert result.free == Decimal("890.00")
    assert result.spent_percent == 11


async def test_overspent_department_has_negative_free(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    memo = await draft_purchase(hotel, "150.50")
    sent = await send(hotel, memo)

    result = await numbers(hotel, hotel.kitchen)

    assert sent is not None and sent.over_limit_by == Decimal("50.50")
    assert result.free == Decimal("-50.50")
    assert result.spent_percent == 150


async def test_correction_row_lowers_limit_and_no_limit_has_no_percent(hotel: Hotel) -> None:
    assert (await numbers(hotel, hotel.kitchen)).spent_percent is None
    await set_limit(hotel, hotel.kitchen, "300")
    await set_limit(hotel, hotel.kitchen, "-100")

    assert (await numbers(hotel, hotel.kitchen)).limit == Decimal("200.00")


async def test_summary_sorted_by_percent_without_limit_last(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        spare = await budgets_api.create_department(
            hotel.controller, budgets_api.NameInput(name="Продажи")
        )
    await set_limit(hotel, hotel.kitchen, "100")
    await set_limit(hotel, hotel.housekeeping, "100")
    await send(hotel, await draft_purchase(hotel, "30"))
    await send(
        hotel,
        await draft_purchase(
            hotel, "60", author=hotel.other_owner, department_id=hotel.housekeeping
        ),
    )

    with tenant_context(hotel.tenant_id):
        summary = await budgets_api.list_numbers(hotel.viewer)

    assert [row.department_id for row in summary] == [hotel.housekeeping, hotel.kitchen, spare.id]
