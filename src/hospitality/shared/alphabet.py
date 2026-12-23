"""Алфавит текста — латиница, кириллица или иной (#1043, spec 0035 §8.2).

Один источник проверки «на каком алфавите написан текст» для наборов evals, счётчика
языка ответа в ходе гостя и рубежа перевода реплики (spec 0089). Без библиотек: буква
относится к алфавиту по имени символа Unicode (`LATIN …`, `CYRILLIC …`), поэтому
казахские `ә`, `қ`, `ү`, русская `ё` и турецкие `ş`, `ğ` попадают в свой алфавит.
Русский и казахский — оба кириллица, английский и турецкий — оба латиница: язык
внутри алфавита этот модуль не различает (определитель языка — позже, #1043 п. 2).
"""

from __future__ import annotations

import enum
import re
import unicodedata
from collections import Counter
from typing import Final

# Пороги «текст написан алфавитом» — одни на счётчик языка ответа
# (`channels/common/reply_language.py`) и рубеж перевода (`ai/reply_language_gate.py`,
# spec 0089). Меньше букв — алфавит гостя не решён: русский гость пишет «wifi» и
# «taxi» латиницей, а ответ ему по-русски верен. «Good morning» и «Где бассейн?» — уже 10+.
MIN_LETTERS: Final = 10
# Доля букв одного алфавита, с которой текст на нём написан. Ответ английскому
# гостю с русским названием ресторана — латиница; трёхъязычный текст (kk, ru, en
# с новой строки) — около 2/3 кириллицы, смесь.
MIN_SHARE: Final = 0.8

# Слово — цепочка букв; дефис и апостроф внутри его не рвут: «Wi-Fi», «check-out»,
# «what's» — по одному слову. `[^\W\d_]` — буква любого алфавита.
_WORD: Final = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")

# Ссылка — не текст на языке: 53 латинские буквы ссылки карты справочника города
# (spec 0085) делали «латиницей» русский ответ «Вот карта: …» (ревью PR #1086).
# Ссылка кончается на пробеле или кавычке, а не на знаке препинания.
_URL: Final = re.compile(r"(?:https?://|www\.)[^\s\"'<>«»]+", re.IGNORECASE)


def _without_urls(text: str) -> str:
    return _URL.sub(" ", text)


class Alphabet(enum.StrEnum):
    """Алфавит буквы; `OTHER` — буква вне латиницы и кириллицы (китайский, арабский, хинди)."""

    LATIN = "latin"
    CYRILLIC = "cyrillic"
    OTHER = "other"


def letter_alphabet(char: str) -> Alphabet | None:
    """Алфавит одного символа; не буква (цифра, знак, эмодзи) — None."""
    if not char.isalpha():
        return None
    name = unicodedata.name(char, "")
    if name.startswith("LATIN"):
        return Alphabet.LATIN
    if name.startswith("CYRILLIC"):
        return Alphabet.CYRILLIC
    return Alphabet.OTHER


def has_cyrillic(text: str) -> bool:
    """Есть ли в тексте хоть одна кириллическая буква — строгая проверка наборов evals."""
    return any(letter_alphabet(char) is Alphabet.CYRILLIC for char in text)


def _letter_counts(text: str) -> Counter[Alphabet]:
    """Буквы текста по алфавитам; буквы ссылок не считаются."""
    return Counter(
        alphabet
        for alphabet in (letter_alphabet(char) for char in _without_urls(text))
        if alphabet is not None
    )


def alphabet_share(text: str, alphabet: Alphabet) -> float | None:
    """Доля букв текста, написанных `alphabet`; в тексте нет букв — None."""
    counts = _letter_counts(text)
    total = sum(counts.values())
    return counts[alphabet] / total if total else None


def dominant_alphabet(text: str, *, min_letters: int, min_share: float) -> Alphabet | None:
    """Алфавит, которым написана доля букв не меньше `min_share`; иначе None.

    None — и когда букв меньше `min_letters`: по «ok» или «101» алфавит гостя не
    узнать. Смесь без явного большинства (трёхъязычный статический текст: казахский
    и русский — кириллица, английский — латиница) тоже None — такой текст ни на
    каком одном алфавите не написан.
    """
    counts = _letter_counts(text)
    total = sum(counts.values())
    if total < min_letters:
        return None
    alphabet, count = counts.most_common(1)[0]
    return alphabet if count >= total * min_share else None


def word_majority(text: str, *, min_letters: int) -> Alphabet | None:
    """Алфавит, которым написано больше половины слов текста; иначе None.

    Алфавит слова — алфавит большинства его букв. Доля букв (`dominant_alphabet`)
    смешанную реплику не решает: в «What time is завтрак?» латиница — 59 % букв,
    но три слова из четырёх (#1284). None — и когда букв меньше `min_letters`, как
    у `dominant_alphabet`. Письмо без пробелов (китайский) даёт одно «слово» на
    фразу, поэтому для «иного» алфавита счёт слов не годится — решает вызывающий.
    """
    if sum(_letter_counts(text).values()) < min_letters:
        return None
    counts: Counter[Alphabet] = Counter()
    for word in _WORD.findall(_without_urls(text)):
        letters = _letter_counts(word)
        if letters:
            counts[letters.most_common(1)[0][0]] += 1
    total = sum(counts.values())
    if not total:
        return None
    alphabet, count = counts.most_common(1)[0]
    return alphabet if count * 2 > total else None
