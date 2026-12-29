"""Расчёт бланка, разбор вписанного, смена по поясу и настройка отеля (spec 0103 §4, §10, §11).

Случаи — суммы демо-бланка «Передача смены» (`staff_portal/demo_handover.py`, выдуманные):
сервер обязан считать их до тиына так же, как считал скрипт ручного бланка. Без базы.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from hospitality.modules.shift_handover.access import is_future, previous_shift, shift_at
from hospitality.modules.shift_handover.blank import number_field, on_blank, parse_sum, signer_slot
from hospitality.modules.shift_handover.calc import Lines, compute
from hospitality.modules.shift_handover.models import LineSource, SheetKind
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.shared.errors import AppError

BANKS = ("Альфа", "Бета", "Гамма")
NOTES = (20_000, 10_000, 5_000, 2_000, 1_000, 500)
ZONE = ZoneInfo("Asia/Almaty")


def _d(value: str) -> Decimal:
    return Decimal(value)


def _count(counts: tuple[int, ...], coins: str) -> Lines:
    lines: dict[tuple[LineSource, str], Decimal] = {
        (LineSource.COUNT, str(note)): Decimal(count)
        for note, count in zip(NOTES, counts, strict=True)
    }
    lines[(LineSource.COUNT, "coins")] = _d(coins)
    return lines


def _mismatch(
    opera: tuple[str, ...], terminals: tuple[str, ...], refund: str, x_cash: str
) -> Lines:
    lines = dict(_count((31, 24, 15, 12, 7, 4), "200"))
    for bank, pms, terminal in zip(BANKS, opera, terminals, strict=True):
        lines[(LineSource.PMS, bank)] = _d(pms)
        lines[(LineSource.TERMINAL, bank)] = _d(terminal)
    lines[(LineSource.ADJUSTMENT, "refund_card")] = _d(refund)
    lines[(LineSource.FISCAL, "cash")] = _d(x_cash)
    lines[(LineSource.FISCAL, "refund_cash")] = _d("12500.00")
    return lines


def test_match_blank_adds_refund_to_terminals_and_has_no_checks() -> None:
    lines = dict(_count((38, 19, 11, 7, 4, 2), "300"))
    for bank, terminal in zip(BANKS, ("2847315.50", "312740.00", "486250.00"), strict=True):
        lines[(LineSource.TERMINAL, bank)] = _d(terminal)
    lines[(LineSource.ADJUSTMENT, "refund_card")] = _d("18450.00")
    lines[(LineSource.PMS, "Альфа")] = _d("1.00")  # чужое бланку «Сходится» не считается

    numbers = compute(SheetKind.MATCH, lines, banks=BANKS, denominations=NOTES)

    assert numbers.terminal_total == _d("3646305.50")
    assert numbers.card_total == _d("3664755.50")
    assert numbers.count_total == _d("1024300")  # 1 024 000 купюрами + 300 монетами
    assert numbers.bills == 81
    assert [cell.amount for cell in numbers.count][:2] == [_d("760000"), _d("190000")]
    assert numbers.pms_total is None and numbers.banks[0].pms is None
    assert (numbers.card_check, numbers.cash_check) == (None, None)


def test_mismatch_blank_checks_match_the_paper_formulas_to_the_tiyn() -> None:
    lines = _mismatch(
        ("3912780.40", "268450.00", "524900.00"),
        ("3871365.15", "268450.00", "524900.00"),
        refund="41415.25",
        x_cash="968200.00",
    )
    numbers = compute(SheetKind.MISMATCH, lines, banks=BANKS, denominations=NOTES)

    assert numbers.pms_total == _d("4706130.40")
    assert numbers.terminal_total == _d("4664715.15")
    assert numbers.difference == _d("41415.25")
    assert [row.difference for row in numbers.banks] == [_d("41415.25"), 0, 0]
    assert numbers.card_check is not None and numbers.card_check.ok
    assert numbers.cash_check is not None and numbers.cash_check.ok  # 968 000 + 200 = X-отчёт
    assert numbers.cash_with_refund == _d("980700.00")
    assert numbers.card_total is None
    # Пересчёт идемпотентен: те же строки — те же ячейки.
    assert compute(SheetKind.MISMATCH, lines, banks=BANKS, denominations=NOTES) == numbers


@pytest.mark.parametrize(
    ("refund", "other", "x_cash", "card", "cash"),
    [
        ("41000.00", "0", "968700.00", "415.25", "-500.00"),  # не объяснено; недостача
        ("41415.25", "100.00", "967700.00", "-100.00", "500.00"),  # «Другое» с лишком; излишек
        ("41000.00", "415.25", "968200.00", "0.00", "0.00"),  # «Другое» объяснило остаток
    ],
)
def test_mismatch_checks_carry_the_signed_remainder(
    refund: str, other: str, x_cash: str, card: str, cash: str
) -> None:
    lines = dict(
        _mismatch(
            ("3912780.40", "268450.00", "524900.00"),
            ("3871365.15", "268450.00", "524900.00"),
            refund=refund,
            x_cash=x_cash,
        )
    )
    lines[(LineSource.ADJUSTMENT, "other")] = _d(other)
    numbers = compute(SheetKind.MISMATCH, lines, banks=BANKS, denominations=NOTES)
    assert numbers.card_check is not None and numbers.cash_check is not None
    assert (numbers.card_check.amount, numbers.card_check.ok) == (_d(card), _d(card) == 0)
    assert (numbers.cash_check.amount, numbers.cash_check.ok) == (_d(cash), _d(cash) == 0)


def test_check_appears_only_when_both_sides_are_filled() -> None:
    only_opera: Lines = {(LineSource.PMS, "Альфа"): _d("100")}
    numbers = compute(SheetKind.MISMATCH, only_opera, banks=BANKS, denominations=NOTES)
    assert (numbers.card_check, numbers.cash_check) == (None, None)
    assert numbers.pms_total == _d("100") and numbers.terminal_total is None
    empty = compute(SheetKind.MISMATCH, {}, banks=BANKS, denominations=NOTES)
    assert empty.count_total is None
    assert (empty.refund_card, empty.bills) == (Decimal(0), 0)


@pytest.mark.parametrize(
    ("text", "whole", "expected"),
    [
        ("484 667,19", False, "484667.19"),
        ("484667.19 тг", False, "484667.19"),
        ("100+37", False, "137"),
        ("100 + 37 - 2", False, "135"),
        ("1 000,5+0,25", False, "1000.75"),
        ("   ", False, None),
        ("12", True, "12"),
        ("10+2", True, "12"),
    ],
)
def test_sum_is_typed_as_a_number_or_an_addition(
    text: str, whole: bool, expected: str | None
) -> None:
    parsed = parse_sum(text, whole=whole)
    assert parsed == (Decimal(expected) if expected is not None else None)


@pytest.mark.parametrize(
    ("text", "whole"),
    [
        ("abc", False),
        ("100-200", False),
        ("1,234", False),
        ("2,5", True),
        ("1e5", False),
        ("+5", False),
    ],
)
def test_unreadable_or_negative_sum_is_refused(text: str, whole: bool) -> None:
    with pytest.raises(AppError) as caught:
        parse_sum(text, whole=whole)
    assert caught.value.code == "ERR-HANDOVER-004"


@pytest.mark.parametrize(
    "name",
    ["pms.Дельта", "terminal.альфа", "count.200", "count.x", "count.0500", "count.²", "cash"],
)
def test_field_outside_the_hotel_blank_is_refused(name: str) -> None:
    with pytest.raises(AppError) as caught:
        number_field(name, BANKS, NOTES)
    assert caught.value.code == "ERR-HANDOVER-003"


def test_signature_lines_are_only_the_three_of_each_side() -> None:
    assert (signer_slot("out.1"), signer_slot("in.3")) == (("out", 0), ("in", 2))
    assert [signer_slot(name) for name in ("out.0", "in.4", "out.02", "out.²", "no.1")] == [
        None
    ] * 5


def test_mismatch_only_lines_are_not_on_the_match_blank() -> None:
    assert not on_blank(LineSource.PMS, "Альфа", SheetKind.MATCH)
    assert not on_blank(LineSource.FISCAL, "cash", SheetKind.MATCH)
    assert not on_blank(LineSource.ADJUSTMENT, "other", SheetKind.MATCH)
    assert on_blank(LineSource.FISCAL, "refund_cash", SheetKind.MATCH)
    assert on_blank(LineSource.ADJUSTMENT, "refund_card", SheetKind.MATCH)
    assert all(on_blank(source, "x", SheetKind.MISMATCH) for source in LineSource)


@pytest.mark.parametrize(
    ("local", "expected_date", "expected_key"),
    [
        (datetime(2026, 12, 10, 7, 59, tzinfo=ZONE), date(2026, 12, 9), "night"),
        (datetime(2026, 12, 10, 8, 0, tzinfo=ZONE), date(2026, 12, 10), "day"),
        (datetime(2026, 12, 10, 23, 30, tzinfo=ZONE), date(2026, 12, 10), "night"),
        (datetime(2026, 12, 11, 2, 0, tzinfo=ZONE), date(2026, 12, 10), "night"),
    ],
)
def test_shift_through_midnight_keeps_its_start_date(
    local: datetime, expected_date: date, expected_key: str
) -> None:
    shift_date, shift = shift_at(ShiftHandoverConfig(), local)
    assert (shift_date, shift.key) == (expected_date, expected_key)


def test_future_shift_is_recognised() -> None:
    config = ShiftHandoverConfig()
    day, night = config.shifts
    now = datetime(2026, 12, 10, 12, 0, tzinfo=ZONE)
    assert not is_future(config, date(2026, 12, 10), day, now)
    assert is_future(config, date(2026, 12, 10), night, now)
    assert not is_future(config, date(2026, 12, 9), night, now)


def test_previous_shift_is_offered_only_from_the_current_one() -> None:
    config = ShiftHandoverConfig()
    day, night = config.shifts
    morning = datetime(2026, 12, 10, 8, 5, tzinfo=ZONE)
    after_midnight = datetime(2026, 12, 10, 2, 0, tzinfo=ZONE)
    today, yesterday = date(2026, 12, 10), date(2026, 12, 9)
    assert previous_shift(config, today, "day", morning) == (yesterday, night)
    assert previous_shift(config, yesterday, "night", after_midnight) == (yesterday, day)
    assert previous_shift(config, yesterday, "night", morning) is None


@pytest.mark.parametrize(
    "settings",
    [
        {"enabled": True},  # без банков раздел не включается
        {"banks": ("Альфа", "альфа")},
        {"banks": (" Альфа",)},
        {"denominations": (500, 1000)},
        {"denominations": ()},
        {"shifts": ({"key": "a", "label": "А", "starts_at": "08:00"},) * 2},
    ],
)
def test_hotel_settings_are_validated(settings: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ShiftHandoverConfig.model_validate(settings)


def test_default_settings_match_the_spec_table() -> None:
    config = ShiftHandoverConfig()
    assert (config.enabled, config.trial, config.banks) == (False, True, ())
    assert [(shift.key, shift.starts_at) for shift in config.shifts] == [
        ("day", "08:00"),
        ("night", "20:00"),
    ]
    assert (config.fiscal_cash_line, config.currency) == ("Наличные", "KZT")
