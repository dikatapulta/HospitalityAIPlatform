"""Что из текста карточки «Продаж» не уходит модели (ADR-030, п. 6; spec 0098 §7).

Поля расчёта и условий менеджер пишет своими словами, и в них бывает имя, название компании или
телефон. Такой текст модель не видит целиком: вместо него — место в фигурных скобках, а сам
текст подставляет программа после ответа (`draft.py`). Правило сделано с запасом: лишний раз
спрятать текст ничего не стоит, он всё равно окажется в письме. Обезличивание самого письма
клиента — другая задача (`TextAnonymizerPort`, #1530).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

# Почта, ссылка, номер из десяти и больше цифр (телефон, БИН/ИИН, счёт), IBAN.
_CONTACT: Final = re.compile(
    r"\S@\S|https?://|\bwww\.|\d(?:[\s()\-]*\d){9,}|\b[A-Z]{2}\d{2}[A-Z0-9]{8,}", re.IGNORECASE
)
# Кавычки и форма собственности — признак названия.
_COMPANY: Final = re.compile(
    r"[«»„“”\"]|\b(?:ТОО|АО|ИП|ООО|ЖШС|АҚ|ЖК|LLP|LLC|Ltd|Inc|JSC|GmbH)\b", re.IGNORECASE
)
# Слово с большой буквы; в середине фразы это фамилия, имя или название («Свадьба Айгерим»).
_CAPITALIZED: Final = re.compile(r"\b[А-ЯЁӘҒҚҢӨҰҮҺІA-Z][а-яёәғқңөұүһіa-z]{2,}")
_PHRASE_START: Final = frozenset(".!?:;\n•*—–-")
_WORD: Final = re.compile(r"[^\W\d_]{3,}")
# Слова названий, которые в условиях и строках расчёта значат самих себя, а не клиента.
_COMMON: Final = frozenset(
    {
        "агентство",
        "группа",
        "компания",
        "отель",
        "сервис",
        "тур",
        "туризм",
        "agency",
        "company",
        "group",
        "hotel",
        "service",
        "services",
        "travel",
    }
)
# Падежное окончание: «Иванов» — «Ивановым»; слово длиннее на столько букв — то же имя.
_ENDING: Final = 3


def is_private(text: str, private: Iterable[str], *, proper_names: bool = True) -> bool:
    """В тексте есть контакт, название или имя — модели он не уходит.

    `private` — имена, названия и контакты карточки (`DraftCard.private`) и сотрудников.
    `proper_names=False` — у типа номера: он пишется с больших букв («Deluxe King»), и слово с
    большой буквы там не имя; контакты, кавычки и имена карточки проверяются и у него."""
    if _CONTACT.search(text) or _COMPANY.search(text):
        return True
    if proper_names and _has_proper_name(text):
        return True
    words = [word.casefold() for word in _WORD.findall(text)]
    names = {name.casefold() for value in private for name in _WORD.findall(value)} - _COMMON
    return any(_same_name(word, name) for word in words for name in names)


def _has_proper_name(text: str) -> bool:
    for match in _CAPITALIZED.finditer(text):
        before = text[: match.start()].rstrip(" \t\u00a0(")
        if before and before[-1] not in _PHRASE_START:
            return True
    return False


def _same_name(word: str, name: str) -> bool:
    stem = name[:-1] if len(name) > 4 else name
    return word.startswith(stem) and len(word) <= len(name) + _ENDING
