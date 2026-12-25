"""Суммы, которых в расчёте нет (spec 0098 §7, ADR-030): пометка «Проверьте суммы».

Суммы в черновик подставляет программа, поэтому любая сумма, которую модель написала сама, —
под вопросом. Проверяется ответ модели до подстановки, с местами в фигурных скобках: деньги с
валютой или без неё, «тысячи» и «миллионы» словом, процент, которого не было в карточке. Дата,
год, число ночей, номеров и гостей — не деньги.
"""

from __future__ import annotations

import re
from typing import Final

_DATE: Final = re.compile(
    r"\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b(?![.,]?\d)|\b\d{4}-\d{2}-\d{2}\b"
)
_YEAR: Final = re.compile(r"\b20\d{2}\b")
_GROUP: Final = r"[ \u00a0\u202f.,']"
_NUMBER: Final = rf"\d{{1,3}}(?:{_GROUP}\d{{3}})+(?:[.,]\d{{1,2}})?(?!\d)|\d+(?:[.,]\d+)?"
_THOUSANDS: Final = r"тыс\.?|тысяч\w*|млн\.?|миллион\w*|мың\w*|thousands?|millions?|mln"
_CURRENCY: Final = (
    r"₸|\$|€|₽|тг\b|тенге\w*|теңге\w*|руб\w*|доллар\w*|евро\b|"
    r"KZT\b|USD\b|EUR\b|RUB\b|tenge\b|dollars?\b|euros?\b"
)
_SPACE: Final = r"[ \u00a0\u202f]?"
_MONEY: Final = re.compile(
    rf"(?:{_CURRENCY}){_SPACE}(?:{_NUMBER})"
    rf"|(?:{_NUMBER}){_SPACE}(?:(?:{_THOUSANDS}){_SPACE})?(?:{_CURRENCY})"
    rf"|(?:{_NUMBER}){_SPACE}(?:{_THOUSANDS})(?!\w)"
    rf"|(?<!\w)(?:{_THOUSANDS})(?!\w)",
    re.IGNORECASE,
)
_PERCENT: Final = re.compile(
    rf"(\d+(?:[.,]\d+)?){_SPACE}(?:%|процент\w*|пайыз\w*|percent\b|per cent\b)", re.IGNORECASE
)
_BARE: Final = re.compile(rf"(?<![\w.,])(?:{_NUMBER})(?!\w)")
_PLACE: Final = re.compile(r"\{[^{}\n]*\}")


def doubtful_sums(answer: str, card: str) -> tuple[str, ...]:
    """Суммы ответа модели, которых программа не ставила, по порядку и без повторов.

    `answer` — ответ до подстановки, `card` — что модель видела: процент из условий договора
    («предоплата 30 %») остаётся процентом договора, а новый — пометка."""
    text = _DATE.sub(" ", _PLACE.sub(" ", answer))
    known = {_plain(value) for value in _PERCENT.findall(card)}
    found: list[str] = []
    for match in _PERCENT.finditer(text):
        if _plain(match.group(1)) not in known:
            found.append(match.group(0))
    text = _PERCENT.sub(" ", text)
    found += _MONEY.findall(text)
    text = _YEAR.sub(" ", _MONEY.sub(" ", text))
    # Число без валюты: сумма от тысячи; столько ночей, номеров и гостей в письме не бывает.
    found += [number for number in _BARE.findall(text) if len(re.sub(r"\D", "", number)) >= 4]
    return tuple(dict.fromkeys(" ".join(item.split()) for item in found))


def _plain(percent: str) -> str:
    """«30», «30,0» и «30.00» — один процент."""
    value = percent.replace(",", ".")
    return value.rstrip("0").rstrip(".") if "." in value else value
