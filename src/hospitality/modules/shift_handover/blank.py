"""Поля бланка кассы и разбор вписанного (spec 0103 §4).

Имя поля — как у ручного бланка кабинета: `kind` — вид бланка; `note` — примечание;
`out.1`…`out.3` и `in.1`…`in.3` — «Смену сдал» и «Смену принял»; `pms.<банк>` — Opera по
банку; `terminal.<банк>` — X-отчёт терминала; `refund_card` — «Возврат +» («Сходится») или
«Возврат по карте за прошлые дни» («Не сходится»); `other` — объяснение «Другое»; `x_cash` —
наличные X-отчёта кассы; `refund_cash` — возврат наличными; `count.<номинал>` — купюр;
`coins` — мелочь одной суммой. Банк и номинал — только из конфига отеля, иначе
ERR-HANDOVER-003.

Сумма вписывается числом или сложением, как в Excel: «484 667,19», «100+37», «100 + 37 - 2»
(ручной бланк, #1661). Только числа и «+»/«-» между ними, без eval; итог меньше нуля — отказ.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from hospitality.modules.shift_handover.errors import bad_value, unknown_field
from hospitality.modules.shift_handover.models import LineSource, SheetKind

FIELD_KIND: Final = "kind"
FIELD_NOTE: Final = "note"
SIGNER_SIDES: Final = ("out", "in")
SIGNERS_PER_SIDE: Final = 3
MAX_NOTE_CHARS: Final = 300
MAX_NAME_CHARS: Final = 60
COINS_KEY: Final = "coins"
# Не больше, чем вмещает NUMERIC(14,2).
_MAX_AMOUNT: Final = Decimal("999999999999.99")
_MAX_QUANTITY: Final = 1_000_000
_SPACES: Final = re.compile(r"\s|тг|₸")
_AMOUNT: Final = re.compile(r"^\d+(?:[.,]\d{1,2})?(?:[+-]\d+(?:[.,]\d{1,2})?)*$")
_WHOLE: Final = re.compile(r"^\d+(?:[+-]\d+)*$")
_TERM: Final = re.compile(r"([+-]?)([^+-]+)")


@dataclass(frozen=True)
class NumberField:
    """Куда ложится сумма поля: источник и ключ строки; `whole` — количество купюр."""

    source: LineSource
    key: str
    whole: bool = False


_FIXED: Final = {
    "refund_card": NumberField(LineSource.ADJUSTMENT, "refund_card"),
    "other": NumberField(LineSource.ADJUSTMENT, "other"),
    "x_cash": NumberField(LineSource.FISCAL, "cash"),
    "refund_cash": NumberField(LineSource.FISCAL, "refund_cash"),
    "coins": NumberField(LineSource.COUNT, COINS_KEY),
}
# Только на бланке «Не сходится»: Opera по банкам, наличные X-отчёта кассы, «Другое».
_MISMATCH_ONLY: Final = frozenset({(LineSource.FISCAL, "cash"), (LineSource.ADJUSTMENT, "other")})


def number_field(name: str, banks: tuple[str, ...], denominations: tuple[int, ...]) -> NumberField:
    """Поле суммы бланка по имени; нет такого на бланке отеля — ERR-HANDOVER-003."""
    if name in _FIXED:
        return _FIXED[name]
    prefix, _, rest = name.partition(".")
    if prefix in ("pms", "terminal") and rest in banks:
        return NumberField(LineSource.PMS if prefix == "pms" else LineSource.TERMINAL, rest)
    # Сверка со строкой номинала, а не int(): «0500» и «²» — не поля бланка.
    if prefix == "count" and rest in {str(note) for note in denominations}:
        return NumberField(LineSource.COUNT, rest, whole=True)
    raise unknown_field(name)


def field_name(source: LineSource, key: str) -> str:
    """Обратно: имя поля бланка по строке редакции."""
    for name, field in _FIXED.items():
        if (field.source, field.key) == (source, key):
            return name
    prefix = {LineSource.PMS: "pms", LineSource.TERMINAL: "terminal", LineSource.COUNT: "count"}
    return f"{prefix[source]}.{key}"


def on_blank(source: LineSource, key: str, kind: SheetKind) -> bool:
    """Есть ли строка на бланке этого вида: «Сходится» не несёт Opera, X-отчёт кассы и «Другое»."""
    if kind is SheetKind.MISMATCH:
        return True
    return source is not LineSource.PMS and (source, key) not in _MISMATCH_ONLY


def signer_slot(name: str) -> tuple[str, int] | None:
    """`out.2` → («out», 1); не строка подписи — None."""
    side, _, number = name.partition(".")
    slots = [str(slot) for slot in range(1, SIGNERS_PER_SIDE + 1)]
    if side in SIGNER_SIDES and number in slots:
        return side, slots.index(number)
    return None


def parse_sum(text: str, *, whole: bool) -> Decimal | None:
    """Вписанное → сумма; пусто — None; неверная запись или итог меньше нуля —
    ERR-HANDOVER-004 (`amount` или `quantity`)."""
    plain = _SPACES.sub("", text)
    if not plain:
        return None
    problem = "quantity" if whole else "amount"
    if not (_WHOLE if whole else _AMOUNT).fullmatch(plain):
        raise bad_value(problem)
    total = Decimal(0)
    for sign, term in _TERM.findall(plain):
        value = Decimal(term.replace(",", "."))
        total += -value if sign == "-" else value
    if total < 0 or total > (_MAX_QUANTITY if whole else _MAX_AMOUNT):
        raise bad_value(problem)
    return total


def parse_kind(text: str) -> SheetKind:
    try:
        return SheetKind(text)
    except ValueError:
        raise unknown_field(FIELD_KIND) from None


def clean_text(text: str, limit: int) -> str:
    """Текст поля: края без пробелов; длиннее предела — ERR-HANDOVER-004 (`text`)."""
    value = text.strip()
    if len(value) > limit:
        raise bad_value("text")
    return value
