"""Использование × тариф (spec 0097 §2.3, ADR-029) — чистые функции, без базы."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from hospitality.modules.billing import api as billing_api
from hospitality.modules.billing.pricing import price_usage, total_of
from hospitality.modules.billing.tests.conftest import plan

_START = datetime(2026, 12, 31, 19, tzinfo=UTC)
_END = datetime(2027, 1, 31, 19, tzinfo=UTC)


def _usage(*, stays: int = 0, llm: str = "0") -> billing_api.UsageCounts:
    return billing_api.UsageCounts(
        period_start=_START,
        period_end=_END,
        stays=stays,
        guest_dialogues=0,
        requests=0,
        staff_accounts=0,
        llm_usd_by_purpose={"guest": Decimal(llm), "mentor": Decimal("0.5")},
    )


def test_room_fund_and_model_spend_above_the_included_amount() -> None:
    lines = price_usage(plan(), _usage(llm="32.004"))

    # $32.004 + $0.5 = $32.504 → сверх $20 — $12.50 (до центов, половина вверх).
    assert [(line.label, line.quantity, line.amount) for line in lines] == [
        ("Номерной фонд, номеров", Decimal(40), Decimal("40000.00")),
        ("Расход на модель сверх включённого, $", Decimal("12.50"), Decimal("6250.00")),
    ]
    assert total_of(lines) == Decimal("46250.00")


def test_spend_below_the_included_amount_costs_nothing() -> None:
    lines = price_usage(plan(), _usage(llm="3"))

    assert lines[1].quantity == Decimal("0.00")
    assert lines[1].amount == Decimal("0.00")
    assert total_of(lines) == Decimal("40000.00")


def test_stays_line_only_with_a_price_and_counts_above_the_included() -> None:
    priced = plan(price_per_stay=Decimal("150.5"), included_stays=10)

    assert [line.label for line in price_usage(plan(), _usage(stays=30))] == [
        "Номерной фонд, номеров",
        "Расход на модель сверх включённого, $",
    ]
    stays_line = price_usage(priced, _usage(stays=30))[1]
    assert (stays_line.quantity, stays_line.amount) == (Decimal(20), Decimal("3010.00"))
    assert price_usage(priced, _usage(stays=4))[1].amount == Decimal("0.00")


def test_zero_prices_give_no_lines_and_zero_total() -> None:
    free = plan(price_per_room=Decimal(0), price_per_extra_llm_usd=Decimal(0))

    assert price_usage(free, _usage(stays=5, llm="99")) == []
    assert total_of([]) == Decimal("0.00")


@pytest.mark.parametrize(
    "changes",
    [
        {"starts_on": date(2027, 1, 15)},
        {"currency": "kzt"},
        {"price_per_room": Decimal("-1")},
        {"price_per_room": Decimal("1.001")},
        {"room_count": -1},
    ],
)
def test_plan_rejects_bad_values(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        plan(**changes)  # type: ignore[arg-type]
