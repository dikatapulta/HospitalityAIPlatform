"""Вид бланка, когда суммы Opera пришли отчётом (spec 0103 §4, §7; ADR-034 §3).

При ручном вводе вид выбирает человек, как на бумаге. После «Подтянуть из Opera» черновик стоит
в виде «Не сходится» — со всеми полями, колонка «Опера» на виду, — а вид при фиксации ставит
сервер: «Сходится», только когда бланк «Не сходится» показал бы, что сходится всё и объяснять
нечего, — проверка по карте сошлась без «Другого», пересчёт не расходится с X-отчётом кассы,
примечания нет. Иначе — «Не сходится», и ничего вписанного бланк не прячет. Новой формулы здесь
нет: решают две проверки `calc.py` (ADR-034 §3 — проверок ровно две).
"""

from __future__ import annotations

from collections.abc import Sequence

from hospitality.modules.shift_handover.calc import compute
from hospitality.modules.shift_handover.models import HandoverLine, SheetKind
from hospitality.modules.shift_handover.reading import Texts, blank_of, line_value
from hospitality.platform.shift_handover_config import ShiftHandoverConfig


def server_kind(
    config: ShiftHandoverConfig, texts: Texts, lines: Sequence[HandoverLine]
) -> SheetKind:
    """Вид подтянутой из Opera редакции по её строкам и примечанию."""
    blank = blank_of(config, lines)
    numbers = compute(
        SheetKind.MISMATCH,
        {(line.source, line.key): line_value(line) for line in lines},
        banks=blank.banks,
        denominations=blank.denominations,
    )
    card, cash = numbers.card_check, numbers.cash_check
    if (
        card is not None
        and card.ok
        and numbers.other == 0
        and (cash is None or cash.ok)
        and not texts.note
    ):
        return SheetKind.MATCH
    return SheetKind.MISMATCH
