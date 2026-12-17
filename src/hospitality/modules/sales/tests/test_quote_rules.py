"""Правила предложения без базы (spec 0106 §4, §6): округление «половина — вверх», сбор от
суммы строк, ночи по месяцам, когда нужно утверждение, «Что изменилось»."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.platform.sales_config import SalesConfig

Kind = sales_api.InquiryKind


def _room(position: int = 1, **fields: Any) -> sales_api.QuoteLineRead:
    values: dict[str, Any] = {
        "position": position,
        "kind": sales_api.QuoteLineKind.ROOM,
        "room_type": "Стандарт",
        "rooms": 10,
        "comp_rooms": 0,
        "check_in": date(2027, 3, 30),
        "check_out": date(2027, 4, 2),
        "included": None,
        "event_kind": None,
        "title": None,
        "quantity": None,
        "price": Decimal("25000"),
        "discount": Decimal("0"),
        "amount": None,
    }
    values.update(fields)
    return sales_api.QuoteLineRead(**values)


def _event(
    kind: str, price: str | None, quantity: str = "1", **fields: Any
) -> sales_api.QuoteLineRead:
    return _room(
        kind=sales_api.QuoteLineKind.EVENT,
        room_type=None,
        rooms=None,
        comp_rooms=None,
        check_in=None,
        check_out=None,
        event_kind=sales_api.EventLineKind(kind),
        title="Строка",
        quantity=Decimal(quantity),
        price=None if price is None else Decimal(price),
        **fields,
    )


def _no_agreement(room_type: str, on: date) -> Decimal | None:
    return None


def test_round_half_up_on_the_boundary() -> None:
    assert sales_api.round_amount(Decimal("12500.50")) == Decimal("12501.00")
    assert sales_api.round_amount(Decimal("12500.49")) == Decimal("12500.00")
    assert sales_api.round_amount(Decimal("2.5")) == Decimal("3.00")  # не банковское


def test_line_amounts_rooms_discount_and_service_charge() -> None:
    lines = [
        # (10 − 1) номеров × 3 ночи × 12 500,50 − 1 000 = 336 513,50 → 336 514
        _room(comp_rooms=1, price=Decimal("12500.50"), discount=Decimal("1000")),
        _event("per_guest", "4999.50", quantity="3"),  # 14 998,50 → 14 999
        _event("service_charge", "10"),  # 10 % от 351 513 = 35 151,3 → 35 151
    ]
    assert sales_api.line_amounts(lines) == [
        Decimal("336514.00"),
        Decimal("14999.00"),
        Decimal("35151.00"),
    ]


def test_charge_without_full_base_is_unknown() -> None:
    lines = [_event("rent", None), _event("service_charge", "10")]
    assert sales_api.line_amounts(lines) == [None, None]


def test_room_line_input_rules() -> None:
    base = {
        "room_type": "Стандарт",
        "rooms": 2,
        "check_in": "2027-01-01",
        "check_out": "2027-01-02",
    }
    with pytest.raises(ValueError, match="comp_rooms"):
        sales_api.RoomLineInput.model_validate({**base, "comp_rooms": 3})
    with pytest.raises(ValueError, match="exceed"):
        sales_api.RoomLineInput.model_validate({**base, "price": "100", "discount": "201"})
    with pytest.raises(ValueError, match="needs a price"):
        sales_api.RoomLineInput.model_validate({**base, "discount": "1"})
    with pytest.raises(ValueError, match="percent"):
        sales_api.EventLineInput(
            event_kind=sales_api.EventLineKind.SERVICE_CHARGE, title="Сбор", price=Decimal("101")
        )


def test_approval_reasons() -> None:
    rules = SalesConfig()
    plain = [_room()]
    assert sales_api.approval_reasons(Kind.GROUP, plain, rules, _no_agreement) == {"group"}
    assert not sales_api.approval_reasons(Kind.BOOKING, plain, rules, _no_agreement)
    discounted = [_room(discount=Decimal("100"))]
    assert sales_api.approval_reasons(Kind.BOOKING, discounted, rules, _no_agreement) == {
        "discount"
    }
    comp = [_room(comp_rooms=1)]
    assert sales_api.approval_reasons(Kind.BOOKING, comp, rules, _no_agreement) == {"comp_rooms"}
    by_rule = SalesConfig(comp_rooms_per=9)  # 10 номеров — один бесплатный по правилу
    assert not sales_api.approval_reasons(Kind.BOOKING, comp, by_rule, _no_agreement)

    def agreement(room_type: str, on: date) -> Decimal | None:
        return Decimal("26000") if room_type == "Стандарт" else None

    assert sales_api.approval_reasons(Kind.BOOKING, plain, rules, agreement) == {"below_agreement"}
    at_rate = [_room(price=Decimal("26000"))]
    assert not sales_api.approval_reasons(Kind.BOOKING, at_rate, rules, agreement)
    no_group_rule = SalesConfig(group_price_needs_approval=False)
    assert not sales_api.approval_reasons(Kind.GROUP, at_rate, no_group_rule, agreement)
    banquet = [_event("item", "5000", discount=Decimal("500"))]
    assert sales_api.approval_reasons(Kind.EVENT, banquet, rules, _no_agreement) == {"discount"}
