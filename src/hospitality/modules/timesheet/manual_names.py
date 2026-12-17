"""ФИО ручного табеля → работник табеля (#1597): в форме отеля нет табельного номера, есть ФИО.

Сравнение — без регистра, «ё» как «е», латинские буквы-двойники как кириллица (латинская «X»
в кириллическом слове у отеля уже встречалась), знаки препинания и лишние пробелы не в счёт.
Полное ФИО ищется среди полных, «Иванов И. И.» — среди «фамилия и первые буквы». Номер
находится, только если работник такой один: строку на двух тёзок программа не отдаёт никому —
ведущий видит её ненайденной. Без БД.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from typing import Final

# Латинские строчные (после `casefold`), похожие на кириллические.
_LOOKALIKES: Final = str.maketrans("aceopxykmthbi", "асеорхукмтнві")
_WORDS = re.compile(r"[^\W\d_]+")

Words = tuple[str, ...]


def name_words(text: str) -> Words:
    """«Хасенов  Ерлан-Ғали» → («хасенов», «ерлан», «ғали»): ключ сравнения ФИО."""
    return tuple(_WORDS.findall(text.casefold().replace("ё", "е").translate(_LOOKALIKES)))


def _initials(words: Words) -> Words:
    return (words[0], *(word[0] for word in words[1:]))


def match_names(names: Iterable[str], people: Iterable[tuple[str, str]]) -> dict[str, str]:
    """ФИО из файла → табельный номер по парам «номер, ФИО»; не найден или тёзок двое — нет."""
    full: defaultdict[Words, set[str]] = defaultdict(set)
    short: defaultdict[Words, set[str]] = defaultdict(set)
    for number, full_name in people:
        words = name_words(full_name)
        if words:
            full[words].add(number)
            short[_initials(words)].add(number)
    found: dict[str, str] = {}
    for name in names:
        words = name_words(name)
        by_initials = len(words) > 1 and all(len(word) == 1 for word in words[1:])
        candidates = (short if by_initials else full).get(words, set())
        if len(candidates) == 1:
            found[name] = next(iter(candidates))
    return found
