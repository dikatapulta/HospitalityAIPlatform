"""Дробь Excel `# ?/?` для просмотра (spec 0077 §5.2, #1926): так её показывает сам Excel.

Код формата разбирает `office_numbers.py`, сюда приходят его знаки. Исполняется только в дочернем
процессе песочницы (`office_view.read_office`).
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Protocol


class Token(Protocol):
    @property
    def kind(self) -> str: ...  # digit, slash, text и прочие — `office_numbers._Token`

    @property
    def text(self) -> str: ...


def show_fraction(tokens: Sequence[Token], value: Decimal) -> str | None:
    """Дробь `# ?/?`: целое, пробел, числитель и знаменатель. Знаменатель из знаков `?` — не
    длиннее их числа, ближайший к числу; записанный цифрами (`# ?/4`) — ровно он, без сокращения.
    Без целой части (`?/?`) целое входит в числитель; дробь округлилась до нуля — только целое."""
    kinds = [token.kind for token in tokens]
    if kinds.count("slash") != 1 or {"point", "comma", "percent", "exponent", "value"} & set(kinds):
        return None
    slash = kinds.index("slash")
    end = slash + 1
    while end < len(tokens) and (kinds[end] == "digit" or tokens[end].text.isdigit()):
        end += 1
    below = "".join(token.text for token in tokens[slash + 1 : end])
    start = slash
    while start > 0 and kinds[start - 1] == "digit":
        start -= 1
    above = "".join(token.text for token in tokens[start:slash])
    whole_slots = [at for at in range(start) if kinds[at] == "digit"]
    if not above or not below or "digit" in kinds[end:]:
        return None
    whole = int(value) if whole_slots else 0
    rest = value - whole
    if below.isdigit() and int(below) > 0 and not below.startswith("0"):
        top, bottom = int((rest * int(below)).quantize(Decimal(1), ROUND_HALF_UP)), int(below)
    else:
        near = Fraction(rest).limit_denominator(10 ** len(below) - 1)
        top, bottom = near.numerator, near.denominator
    if whole_slots and top == bottom:
        whole, top = whole + 1, 0
    fraction = f"{_pad(str(top), above, left=True)}/{_pad(str(bottom), below, left=False)}"
    if whole_slots and not top:
        fraction = " " * len(fraction)  # как в Excel: на месте пустой дроби — пробелы
    signs = "".join(tokens[at].text for at in whole_slots)
    shown = str(whole) if whole or not top else "0" if "0" in signs else ""
    out: list[str] = []
    for at, token in enumerate(tokens):
        if whole_slots and at == whole_slots[-1]:
            out.append(shown)
        elif at == start:
            out.append(fraction)
        elif token.kind == "text" and not start < at < end:
            out.append(token.text)
    return "".join(out).strip()


def _pad(digits: str, signs: str, *, left: bool) -> str:
    """Числитель — вправо, знаменатель — влево: на месте недостающих `?` пробелы, `0` — нули."""
    lack = len(signs) - len(digits)
    if lack <= 0 or signs.isdigit():
        return digits
    fill = "".join({"?": " ", "0": "0"}.get(sign, "") for sign in signs[:lack])
    return fill + digits if left else digits + fill.replace("0", " ")
