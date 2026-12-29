"""Расчёт бланка кассы на сервере, в `Decimal` (spec 0103 §4, ADR-034 §3).

Формулы — нынешнего бумажного бланка и ручного бланка кабинета, перенесённые сюда из шаблона
и скрипта страницы:

- «Сходится»: итог = Σ терминалов + «Возврат +»; наличные — итог пересчёта.
- «Не сходится»: разница = Σ Opera − Σ X-отчётов терминалов, по каждому банку — числом, без
  оценки; наличные X-отчёта кассы + возврат наличными = итого.
- Пересчёт: Σ номинал × купюр + мелочь.
- Проверки — только у «Не сходится», ровно две: по карте
  `Σ Opera − Σ X-отчёт − Σ объяснений = 0`, по наличным `пересчёт − наличные X-отчёта = 0`.
  Проверка появляется, когда заполнены обе её стороны, как на ручном бланке.

Функция чистая: те же строки дают те же ячейки — пересчёт идемпотентен.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Final

from hospitality.modules.shift_handover.blank import COINS_KEY
from hospitality.modules.shift_handover.models import LineSource, SheetKind
from hospitality.modules.shift_handover.schemas import BankRow, Check, CountCell, SheetNumbers

Lines = Mapping[tuple[LineSource, str], Decimal]
_ZERO: Final = Decimal("0.00")


def _total(values: list[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    return sum(present, _ZERO) if present else None


def _check(amount: Decimal) -> Check:
    return Check(ok=amount == 0, amount=amount)


def compute(
    kind: SheetKind, lines: Lines, *, banks: tuple[str, ...], denominations: tuple[int, ...]
) -> SheetNumbers:
    """Все ячейки бланка вида `kind` по строкам редакции (`(источник, ключ) → значение`;
    у пересчёта по номиналам значение — количество купюр)."""
    mismatch = kind is SheetKind.MISMATCH
    rows = []
    for bank in banks:
        pms = lines.get((LineSource.PMS, bank)) if mismatch else None
        terminal = lines.get((LineSource.TERMINAL, bank))
        difference = pms - terminal if pms is not None and terminal is not None else None
        rows.append(BankRow(bank=bank, pms=pms, terminal=terminal, difference=difference))
    pms_total = _total([row.pms for row in rows])
    terminal_total = _total([row.terminal for row in rows])
    refund_card = lines.get((LineSource.ADJUSTMENT, "refund_card"), _ZERO)
    other = lines.get((LineSource.ADJUSTMENT, "other"), _ZERO) if mismatch else _ZERO

    count = []
    for note in denominations:
        quantity = lines.get((LineSource.COUNT, str(note)))
        count.append(
            CountCell(
                note=note,
                quantity=int(quantity) if quantity is not None else None,
                amount=note * quantity if quantity is not None else None,
            )
        )
    coins = lines.get((LineSource.COUNT, COINS_KEY))
    count_total = _total([cell.amount for cell in count] + [coins])
    x_cash = lines.get((LineSource.FISCAL, "cash")) if mismatch else None
    refund_cash = lines.get((LineSource.FISCAL, "refund_cash"), _ZERO)

    difference = (
        pms_total - terminal_total if pms_total is not None and terminal_total is not None else None
    )
    card_check = _check(difference - refund_card - other) if difference is not None else None
    cash_check = (
        _check(count_total - x_cash) if count_total is not None and x_cash is not None else None
    )
    return SheetNumbers(
        banks=tuple(rows),
        pms_total=pms_total,
        terminal_total=terminal_total,
        difference=difference,
        refund_card=refund_card,
        other=other,
        card_total=(
            terminal_total + refund_card if not mismatch and terminal_total is not None else None
        ),
        count=tuple(count),
        coins=coins,
        bills=sum(cell.quantity or 0 for cell in count),
        count_total=count_total,
        x_cash=x_cash,
        refund_cash=refund_cash,
        cash_with_refund=x_cash + refund_cash if x_cash is not None else None,
        card_check=card_check,
        cash_check=cash_check,
    )
