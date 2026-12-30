"""Число ячейки Excel — текстом, как его показывает русский Excel (spec 0077 §5.2, #1911).

В файле лежит число и код формата: `46387` и `dd.mm.yyyy` — «31.12.2026», `0.125` и `0.0%` —
«12,5%». Код разбирается сам: разделы через `;`, условия, проценты, разряды, даты, `[h]:mm`,
знаки в кавычках. Разделители — русские: запятая и неразрывный пробел.

Дроби (`# ?/?`, `# ?/4`) — как у Excel: ближайшая дробь со знаменателем не длиннее записанного.
Чего здесь нет (дробь с процентом, запятой или степенью) — `None`: число покажут без своего формата
и назовут это. Отличия от Excel намеренные, их два: в «Общем» длинное целое (БИН, ИИН, счёт)
показано всеми цифрами, а не «1,23457E+11»; у отрицательного числа, которое Excel отличает одним
цветом (`#,##0;[Red]#,##0`), стоит минус — цвета в просмотре нет.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from typing import Final

from hospitality.platform.office_fractions import show_fraction

GENERAL: Final = "General"
_THOUSANDS: Final = "\u00a0"
_GENERAL_DIGITS: Final = 10  # «Общий» формат: 10 значащих цифр у дробного числа
_FULL_INTEGER: Final = Decimal(10) ** 15  # дальше Excel цифр и не хранит
_MAX_SERIAL: Final = 2_958_466  # 31.12.9999 — последний день, который знает Excel
_LEAP_BUG: Final = 60  # Excel верит в 29.02.1900: до него счёт дней сдвинут на один
_DAY_MS: Final = 86_400_000
_ENGLISH: Final = 0x09  # младшие биты языка в `[$-409]`

# Форматы, которые в файле — только номером (ECMA-376, ч. 1, §18.8.30); даты — как у русского
# Excel. 5–8, 42 и 44 — денежные: знака валюты в файле нет, его ставит Excel того, кто открыл
# файл, — у бухгалтерии отеля в Казахстане это «₸» (#1926).
_TENGE: Final = '\\ "₸"'
BUILTIN: Final = {
    0: GENERAL, 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00",
    5: f"#,##0{_TENGE};-#,##0{_TENGE}", 6: f"#,##0{_TENGE};[Red]-#,##0{_TENGE}",
    7: f"#,##0.00{_TENGE};-#,##0.00{_TENGE}", 8: f"#,##0.00{_TENGE};[Red]-#,##0.00{_TENGE}",
    9: "0%", 10: "0.00%", 11: "0.00E+00", 12: "# ?/?", 13: "# ??/??", 14: "dd.mm.yyyy",
    15: "dd.mmm.yy", 16: "dd.mmm", 17: "mmm.yy",
    18: "h:mm AM/PM", 19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss", 22: "dd.mm.yyyy h:mm",
    37: "#,##0;-#,##0", 38: "#,##0;-#,##0", 39: "#,##0.00;-#,##0.00", 40: "#,##0.00;-#,##0.00",
    41: '#,##0;-#,##0;"-"', 43: '#,##0.00;-#,##0.00;"-"', 45: "mm:ss", 46: "[h]:mm:ss",
    42: f'_-* #,##0{_TENGE}_-;\\-* #,##0{_TENGE}_-;_-* "-"{_TENGE}_-;_-@_-',
    44: f'_-* #,##0.00{_TENGE}_-;\\-* #,##0.00{_TENGE}_-;_-* "-"??{_TENGE}_-;_-@_-',
    47: "mm:ss.0", 48: "##0.0E+0", 49: "@",
}  # fmt: skip
_MONTHS: Final = (
    "январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь",
    "октябрь", "ноябрь", "декабрь",
)  # fmt: skip
_MONTHS_OF: Final = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
    "октября", "ноября", "декабря",
)  # fmt: skip
_DAYS: Final = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
)  # fmt: skip
_DAYS_SHORT: Final = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

_TOKEN: Final = re.compile(
    r'"(?P<quoted>[^"]*)"|\\(?P<escaped>.)|_(?P<space>.)|\*(?P<fill>.)|\[(?P<bracket>[^\]]*)\]'
    r"|(?P<general>General)|(?P<half>AM/PM|A/P)|(?P<date>y+|m+|d+|h+|s+)|(?P<exponent>E[+-])"
    r"|(?P<mark>[0#?.,%@])|(?P<slash>/)|(?P<other>.)",
    re.IGNORECASE | re.DOTALL,
)
# Дата и время «как в настройках компьютера»: у русского Windows — длинная дата и время так.
_SYSTEM: Final = {"F800": 'd mmmm yyyy" г."', "F400": "h:mm:ss"}
_SYSTEM_CODE: Final = re.compile(r"\[\$-(F800|F400)\]", re.IGNORECASE)
# Дефис между буквами — часть слова («к-т»), а не знак минуса.
_MINUS: Final = re.compile(r"[−(]|(?<![^\W\d_])-|-(?![^\W\d_])")
_CONDITION: Final = re.compile(r"(<=|>=|<>|<|>|=)\s*(-?\d+(?:\.\d+)?)")
_ELAPSED: Final = re.compile(r"h+|m+|s+", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str  # text, digit, point, comma, percent, exponent, general, value, date, elapsed, half
    text: str


@dataclass(frozen=True, slots=True)
class _Section:
    tokens: tuple[_Token, ...]
    condition: tuple[str, Decimal] | None
    english: bool
    colored: bool


def show_number(raw: float, code: str, *, date1904: bool = False) -> str | None:
    """Число в формате `code`; такого формата здесь нет — None."""
    exact = Decimal(f"{raw:.15g}")  # Excel хранит 15 цифр, хвост двоичной дроби — не его
    if system := _SYSTEM_CODE.search(code):
        code = _SYSTEM[system[1].upper()]
    section, own_sign = _choose(_sections(code), exact)
    if section is None:
        return "#" * 8
    kinds = {token.kind for token in section.tokens}
    if kinds & {"date", "elapsed"}:
        return _show_moment(section, raw, date1904)
    size = abs(exact)
    if "slash" in kinds:
        out = show_fraction(section.tokens, size)
    elif "exponent" in kinds:
        out = _show_exponent(section, size)
    else:
        out = _show_plain(section, size)
    if out is None:
        return None
    return f"-{out}" if exact < 0 and not own_sign else out


def show_general(exact: Decimal) -> str:
    """Формат «Общий»."""
    if exact == exact.to_integral_value() and abs(exact) < _FULL_INTEGER:
        return str(int(exact))
    size = abs(exact)
    if Decimal("0.0001") <= size < Decimal(10) ** _GENERAL_DIGITS:
        whole = len(str(int(size)))
        shown = exact.quantize(Decimal(1).scaleb(whole - _GENERAL_DIGITS), ROUND_HALF_UP)
        return f"{shown:f}".rstrip("0").rstrip(".").replace(".", ",")
    mantissa, _, exponent = f"{exact:.5E}".partition("E")
    return f"{mantissa.rstrip('0').rstrip('.').replace('.', ',')}E{int(exponent):+03d}"


# --- Разбор кода --------------------------------------------------------------


@lru_cache(maxsize=512)
def _sections(code: str) -> tuple[_Section, ...]:
    sections: list[_Section] = []
    tokens: list[_Token] = []
    condition: tuple[str, Decimal] | None = None
    english = colored = False
    for match in _TOKEN.finditer(code):
        kind, text = match.lastgroup or "", match[match.lastgroup or 0]
        if kind == "other" and text == ";":
            sections.append(_section(tokens, condition, english, colored))
            tokens, condition, english, colored = [], None, False, False
        elif kind == "bracket":
            if found := _CONDITION.fullmatch(text.strip()):
                condition = (found[1], Decimal(found[2]))
            elif _ELAPSED.fullmatch(text):
                tokens.append(_Token("elapsed", text.lower()))
            elif text.startswith("$"):  # «[$₸-43F]»: знак валюты и язык
                sign, _, language = text[1:].rpartition("-") if "-" in text else (text[1:], "", "")
                english = english or _is_english(language)
                tokens.append(_Token("text", sign))
            else:  # цвет
                colored = True
        elif kind != "fill":
            tokens.append(_token(kind, text))
    sections.append(_section(tokens, condition, english, colored))
    return tuple(sections)


def _is_english(language: str) -> bool:
    try:
        return int(language, 16) & 0x3FF == _ENGLISH
    except ValueError:
        return False


def _token(kind: str, text: str) -> _Token:
    if kind == "space":
        return _Token("text", " ")
    if kind == "date":
        return _Token("date", text.lower())
    if kind == "mark":
        known = {".": "point", ",": "comma", "%": "percent", "@": "value"}
        return _Token(known.get(text, "digit"), text)
    if kind in {"exponent", "general", "half", "slash"}:
        return _Token(kind, text)
    return _Token("text", text)


def _section(
    tokens: list[_Token], condition: tuple[str, Decimal] | None, english: bool, colored: bool
) -> _Section:
    """Раздел: `m` рядом с часами или секундами — минуты; `/` вне дроби — просто знак."""
    timed = [at for at, token in enumerate(tokens) if token.kind in {"date", "elapsed"}]
    fraction = not timed and {"slash", "digit"} <= {token.kind for token in tokens}
    out = [
        _Token("text", "/") if token.kind == "slash" and not fraction else token for token in tokens
    ]
    for place, at in enumerate(timed):
        if out[at].kind != "date" or out[at].text not in {"m", "mm"}:
            continue
        before = out[timed[place - 1]].text if place else ""
        after = out[timed[place + 1]].text if place + 1 < len(timed) else ""
        if before.startswith("h") or after.startswith("s"):
            out[at] = _Token("date", out[at].text.replace("m", "n"))
    return _Section(tuple(out), condition, english, colored)


def _choose(sections: tuple[_Section, ...], value: Decimal) -> tuple[_Section | None, bool]:
    """Раздел для числа и пишет ли он свой знак минуса сам."""
    if any(section.condition for section in sections[:2]):
        for section in sections[:3]:
            if section.condition is None or _holds(section.condition, value):
                return section, _minuses(section) > 0
        return None, False
    if value < 0 and len(sections) > 1:
        return sections[1], not _only_color_tells(*sections[:2])
    if value == 0 and len(sections) > 2:
        return sections[2], True
    return sections[0], False


def _minuses(section: _Section) -> int:
    texts = (token.text for token in section.tokens if token.kind == "text")
    return sum(len(_MINUS.findall(text)) for text in texts)


def _only_color_tells(positive: _Section, negative: _Section) -> bool:
    """Минус в Excel передаёт один цвет: `#,##0;[Red]#,##0`. Дефис из слов есть в обоих разделах
    и минусом не считается; `0;0` без цвета знака не показывает и сам Excel."""
    return (
        (positive.colored or negative.colored)
        and _minuses(negative) <= _minuses(positive)
        and any(token.kind in {"digit", "general", "value"} for token in negative.tokens)
    )


def _holds(condition: tuple[str, Decimal], value: Decimal) -> bool:
    sign, edge = condition
    return {
        "<": value < edge, "<=": value <= edge, ">": value > edge,
        ">=": value >= edge, "=": value == edge, "<>": value != edge,
    }[sign]  # fmt: skip


# --- Числа --------------------------------------------------------------------


def _show_plain(section: _Section, value: Decimal) -> str:
    tokens = section.tokens
    points = [at for at, token in enumerate(tokens) if token.kind == "point"]
    point = points[0] if points else len(tokens)
    digits = [at for at, token in enumerate(tokens) if token.kind == "digit"]
    whole = [at for at in digits if at < point]
    tail = [at for at in digits if at > point]
    commas = [at for at, token in enumerate(tokens) if token.kind == "comma"]
    grouped = bool(whole) and any(whole[0] < at < whole[-1] for at in commas)
    last = digits[-1] if digits else -1
    # Запятая после последнего знака числа — «в тысячах».
    scale = sum(1 for at in commas if (whole and whole[-1] < at < point) or at > last >= 0)
    percents = sum(1 for token in tokens if token.kind == "percent")
    scaled = value.scaleb(2 * percents - 3 * scale)
    shown = scaled.quantize(Decimal(1).scaleb(-len(tail)), ROUND_HALF_UP)
    left, _, right = f"{shown:f}".partition(".")
    slots = _whole_slots(tokens, whole, left.lstrip("0"), grouped)
    slots |= _tail_slots(tokens, tail, right)
    out: list[str] = []
    for at, token in enumerate(tokens):
        if token.kind == "digit":
            out.append(slots[at])
        elif token.kind == "point":
            out.append("," if at == point else ".")
        elif token.kind in {"text", "percent"}:
            out.append(token.text)
        elif token.kind in {"general", "value"}:
            out.append(show_general(value))
    return "".join(out).strip()


def _whole_slots(
    tokens: tuple[_Token, ...], places: list[int], digits: str, grouped: bool
) -> dict[int, str]:
    """Цифры целой части по знакам `0 # ?` справа налево; лишние — на самый левый."""
    slots: dict[int, str] = {}
    done = 0
    for at in reversed(places):
        first = at == places[0]
        taken = digits if first else digits[-1:]
        digits = digits[: len(digits) - len(taken)]
        if not taken:
            taken = {"0": "0", "?": " "}.get(tokens[at].text, "")
        piece = ""
        for sign in reversed(taken):
            if grouped and done and done % 3 == 0 and sign.isdigit():
                piece = _THOUSANDS + piece
            piece = sign + piece
            done += sign.isdigit()
        slots[at] = piece
    return slots


def _tail_slots(tokens: tuple[_Token, ...], places: list[int], digits: str) -> dict[int, str]:
    slots: dict[int, str] = {}
    trailing = True
    for at, sign in reversed(list(zip(places, digits, strict=False))):
        trailing = trailing and sign == "0"
        empty = {"#": "", "?": " "}.get(tokens[at].text)
        slots[at] = empty if trailing and empty is not None else sign
    return slots


def _show_exponent(section: _Section, value: Decimal) -> str:
    tokens = section.tokens
    at = next(place for place, token in enumerate(tokens) if token.kind == "exponent")
    head = tokens[:at]
    point = next((place for place, token in enumerate(head) if token.kind == "point"), at)
    decimals = sum(1 for token in head[point:] if token.kind == "digit")
    step = max(1, sum(1 for token in head[:point] if token.kind == "digit"))
    power = value.adjusted() // step * step if value else 0
    mantissa = value.scaleb(-power).quantize(Decimal(1).scaleb(-decimals), ROUND_HALF_UP)
    if mantissa >= Decimal(10) ** step:  # 9,999 округлилось до 10
        power, mantissa = power + step, mantissa.scaleb(-step).quantize(mantissa, ROUND_HALF_UP)
    width = sum(1 for token in tokens[at:] if token.kind == "digit")
    sign = "-" if power < 0 else "+" if tokens[at].text.endswith("+") else ""
    return f"{mantissa:f}".replace(".", ",") + f"E{sign}{abs(power):0{width}d}"


# --- Даты и время -------------------------------------------------------------


def _show_moment(section: _Section, raw: float, date1904: bool) -> str:
    if raw < 0 or raw >= _MAX_SERIAL:
        return "#" * 8
    fraction = sum(
        1
        for before, token in zip(section.tokens, section.tokens[1:], strict=False)
        if token.kind == "digit" and before.kind in {"point", "digit"}
    )
    step = 10 ** (3 - min(fraction, 3))
    total = round(raw * _DAY_MS / step) * step
    days, rest = divmod(total, _DAY_MS)
    epoch = (1904, 1, 1) if date1904 else (1899, 12, 31 if days < _LEAP_BUG else 30)
    base = datetime(*epoch)  # noqa: DTZ001 — дата ячейки без пояса
    moment = base + timedelta(days=days, milliseconds=rest)
    half = any(token.kind == "half" for token in section.tokens)
    has_day = any(token.kind == "date" and token.text in {"d", "dd"} for token in section.tokens)
    subseconds = iter(f"{rest % 1000:03d}")
    out: list[str] = []
    for token in section.tokens:
        if token.kind == "elapsed":
            unit = {"h": 3_600_000, "m": 60_000, "s": 1000}[token.text[0]]
            out.append(f"{total // unit:0{len(token.text)}d}")
        elif token.kind == "date" and token.text[0] in "hns":
            out.append(_clock(token.text, moment, half))
        elif token.kind == "date":
            zero_day = days == 0 and not date1904 and token.text in {"d", "dd"}
            shown = "00"[: len(token.text)] if zero_day else None  # «00.01.1900», как в Excel
            month = moment + timedelta(days=1) if days == 0 and not date1904 else moment
            out.append(shown or _calendar(token.text, month, section.english, has_day))
        elif token.kind == "half":
            out.append("AM" if moment.hour < 12 else "PM")
        elif token.kind == "digit":
            out.append(next(subseconds, "0"))
        elif token.kind in {"point", "comma"}:
            out.append("," if token.kind == "point" and fraction else token.text)
        elif token.kind == "text":
            out.append(token.text)
    return "".join(out).strip()


def _clock(code: str, moment: datetime, half: bool) -> str:
    part = {"h": moment.hour, "n": moment.minute, "s": moment.second}[code[0]]
    if code[0] == "h" and half:
        part = part % 12 or 12
    return f"{part:0{min(len(code), 2)}d}"


def _calendar(code: str, moment: datetime, english: bool, has_day: bool) -> str:
    letter, size = code[0], len(code)
    if letter == "y":
        return f"{moment.year % 100:02d}" if size <= 2 else str(moment.year)
    if letter == "d":
        if size <= 2:
            return f"{moment.day:0{size}d}"
        if english:
            return (calendar.day_abbr if size == 3 else calendar.day_name)[moment.weekday()]
        return (_DAYS_SHORT if size == 3 else _DAYS)[moment.weekday()]
    if size <= 2:
        return f"{moment.month:0{size}d}"
    if english:
        name = (calendar.month_abbr if size == 3 else calendar.month_name)[moment.month]
    else:
        name = (_MONTHS_OF if has_day and size == 4 else _MONTHS)[moment.month - 1]
    return name[:3] if size == 3 else name[:1].upper() if size == 5 else name
