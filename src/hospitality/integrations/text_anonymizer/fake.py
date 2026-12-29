"""Fake-адаптер обезличивания (ADR-007, spec 0100 §10): значения карточки и шаблоны, без модели.

Обычный адаптер порта `TextAnonymizerPort`: тот же контракт и те же контрактные тесты, что у
настоящего. Подменяет известное из карточки и то, что видно по форме: почту, телефон, БИН/ИИН.
**Незнакомое имя, имя в другом падеже или латиницей он не найдёт** — для живых писем клиентов он
не годится, он для тестов, dev и staging. `unavailable = True` — обезличиватель лежит.

Сомнение решается в пользу метки: лишняя метка вернётся на место, пропущенная почта — нет.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Final

from hospitality.shared.ports.text_anonymizer import (
    PLACEHOLDER,
    Anonymized,
    KnownValues,
    PlaceholderKind,
    Replacement,
    TextAnonymizerUnavailableError,
    build_placeholder,
    validate_anonymize_text,
)

_SPACE: Final = r"[ \t\u00a0\u202f]"
# Перенос строки внутри номера: почтовые программы рвут длинную строку, «>» — знак цитаты.
_WRAP: Final = r"(?:\r?\n[ \t>]{0,3})?"
# Между цифрами номера: пробелы, скобки, точка, дефис, тире — и один перенос строки.
_GAP: Final = rf"[ \t\u00a0\u202f().\-–]{{0,3}}{_WRAP}"
# У номера другой страны длина неизвестна: « – » между числами его заканчивает.
_ABROAD_GAP: Final = rf"(?:{_SPACE}{{0,2}}\({_SPACE}?|\){_SPACE}{{0,2}}|[.\-–]|{_SPACE}{{1,2}})?"
_PATTERNS: Final = (
    # Числа повторов ограничены: длинный текст без «@» проверяется за линейное время.
    (
        PlaceholderKind.EMAIL,
        re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]{1,64}@(?:[\w-]{1,63}\.){1,8}[\w-]{2,63}"),
    ),
    # Двенадцать цифр группами — БИН/ИИН, только когда похожи на него: год, месяц и день (у БИН
    # вместо дня — цифра вида 4–6). Иначе это две суммы или номера комнат подряд.
    (
        PlaceholderKind.BIN_IIN,
        re.compile(
            r"(?<!\d)(?:\d{12}|\d\d(?:0[1-9]|1[0-2])[0-6]\d[ -]\d{6}"
            r"|\d\d(?:0 [1-9]|1 [0-2])[0-6]\d \d{3} \d{3})(?!\d)"
        ),
    ),
    # С «+»: +7 — ровно 11 цифр («+7 701 123 45 67 – 15 номеров» не забирает «15»), другая
    # страна — до 15; перенос строки внутри — только пока цифр меньше десяти.
    (
        PlaceholderKind.PHONE,
        re.compile(
            rf"\+{_SPACE}?(?:7(?:{_GAP}\d){{10}}(?!\d)"
            rf"|\d(?:{_ABROAD_GAP}\d){{9,14}}(?!\d)"
            rf"|\d(?:{_ABROAD_GAP}{_WRAP}\d){{7,14}}(?!\d))"
        ),
    ),
    (PlaceholderKind.PHONE, re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{2}(?![\d-])")),
)
# Без «+»: «8 (701) …», «7701…», «701 …». Код — три цифры подряд: «7.01.2027» — не номер.
_LOCAL_PHONE: Final = re.compile(
    rf"(?<!\d)(?:\(?7\d{{2}}(?:{_GAP}\d){{7}}|[78]{_GAP}\d{{3}}(?:{_GAP}\d){{7}})(?!\d)"
)
_SUM: Final = rf"\d{{1,3}}(?:{_SPACE}\d{{3}}){{1,4}}"
_SUM_JOIN: Final = rf"{_SPACE}{{0,2}}(?:[\-–]|\r?\n)?{_SPACE}{{0,2}}"
# «7 500 000 - 8 500 000»: тройки цифр, за ними не цифра или новая сумма, — а не «8 701 123 45 67».
# Повторы ограничены: длинный столбик сумм проверяется за линейное время.
_SUMS: Final = re.compile(
    rf"{_SUM}(?:{_SUM_JOIN}{_SUM}){{0,3}}(?:(?!{_SUM_JOIN}\d)|(?={_SUM_JOIN}{_SUM}))"
)

_WORD: Final = re.compile(r"[^\W_]+")
_NOT_WORD: Final = re.compile(r"[\W_]+")
_NOT_DIGIT: Final = re.compile(r"\D")
_LEGAL_FORMS: Final = frozenset(
    ("тоо", "ао", "ип", "ооо", "жшс", "ақ", "llp", "llc", "jsc", "ltd", "inc", "gmbh")
)
# Слово короче — только с заглавной: фамилия «Ли», но не частица «ли».
_ANY_CASE_LENGTH: Final = 4
_MIN_NAME_WORD: Final = 2
_MIN_PHONE_DIGITS: Final = 5
_MOBILE_DIGITS: Final = 10


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    kind: PlaceholderKind


class FakeTextAnonymizerAdapter:
    backend = "fake"

    def __init__(self) -> None:
        self.unavailable = False

    async def anonymize(self, text: str, known: KnownValues) -> Anonymized:
        validate_anonymize_text(text)
        if self.unavailable:
            raise TextAnonymizerUnavailableError("fake text anonymizer is marked unavailable")
        # «й» из двух символов (так пишет macOS) — то же «й», что в карточке.
        source = unicodedata.normalize("NFC", text)
        return _replace(source, _merge(_find(source, known)))

    async def check(self) -> bool:
        return not self.unavailable


def _find(source: str, known: KnownValues) -> Iterator[_Span]:
    for kind, pattern in (*_known_patterns(known), *_PATTERNS):
        for match in pattern.finditer(source):
            yield _Span(match.start(), match.end(), kind)
    yield from _local_phones(source)


def _local_phones(source: str) -> Iterator[_Span]:
    """Номера без «+» — кроме сумм и столбика чисел: в номере не больше одного переноса строки."""
    position = 0
    while match := _LOCAL_PHONE.search(source, position):
        if match.group().count("\n") > 1 or _SUMS.match(source, match.start()):
            position = match.start() + 1
            continue
        yield _Span(match.start(), match.end(), PlaceholderKind.PHONE)
        position = match.end()


def _merge(spans: Iterable[_Span]) -> list[_Span]:
    """Пересёкшиеся находки — одна, на всю их длину: вид берётся у начавшейся раньше, а при
    общем начале — у длинной. Так имя внутри адреса почты не рвёт адрес на части."""
    merged: list[_Span] = []
    for span in sorted(spans, key=lambda item: (item.start, -item.end)):
        if merged and span.start < merged[-1].end:
            last = merged[-1]
            merged[-1] = _Span(last.start, max(last.end, span.end), last.kind)
        else:
            merged.append(span)
    return merged


def _replace(source: str, spans: list[_Span]) -> Anonymized:
    written = set(PLACEHOLDER.findall(source))
    numbers: Counter[PlaceholderKind] = Counter()
    replacements: dict[tuple[PlaceholderKind, str], Replacement] = {}
    parts: list[str] = []
    cursor = 0
    for span in spans:
        original = source[span.start : span.end]
        key = (span.kind, _same_value_key(span.kind, original))
        if key not in replacements:
            replacements[key] = Replacement(
                _next_placeholder(span.kind, numbers, written), span.kind, original
            )
        parts += (source[cursor : span.start], replacements[key].placeholder)
        cursor = span.end
    parts.append(source[cursor:])
    return Anonymized("".join(parts), tuple(replacements.values()))


def _next_placeholder(
    kind: PlaceholderKind, numbers: Counter[PlaceholderKind], written: set[str]
) -> str:
    """Следующая метка вида, которой в исходном тексте нет."""
    while True:
        numbers[kind] += 1
        placeholder = build_placeholder(kind, numbers[kind])
        if placeholder not in written:
            return placeholder


def _same_value_key(kind: PlaceholderKind, original: str) -> str:
    """Ключ «то же значение»: номер — цифрами с семёркой, остальное — без регистра, «ё» и знаков."""
    if kind is PlaceholderKind.PHONE:
        digits = _NOT_DIGIT.sub("", original)
        if len(digits) == _MOBILE_DIGITS + 1 and digits[0] == "8":
            return "7" + digits[1:]
        return "7" + digits if len(digits) == _MOBILE_DIGITS else digits
    if kind is PlaceholderKind.BIN_IIN:
        return _NOT_DIGIT.sub("", original)
    folded = original.casefold().replace("ё", "е")
    if kind is PlaceholderKind.EMAIL:
        return folded
    return _NOT_WORD.sub(" ", folded).strip()


def _known_patterns(known: KnownValues) -> Iterator[tuple[PlaceholderKind, re.Pattern[str]]]:
    for value in known.people:
        if words := _words(value):
            yield PlaceholderKind.PERSON, _person_pattern(words)
    for value in known.organizations:
        words = _words(value)
        # Форма «ТОО» никого не называет: остаётся в тексте, «ТОО „[КОМПАНИЯ_1]“».
        core = [word for word in words if word.casefold() not in _LEGAL_FORMS] or words
        if core:
            yield PlaceholderKind.ORGANIZATION, re.compile(_in_order(core))
    for value in known.emails:
        if address := unicodedata.normalize("NFC", value).strip():
            pattern = rf"(?<!\w){re.escape(address)}(?!\w)"
            yield PlaceholderKind.EMAIL, re.compile(pattern, re.IGNORECASE)
    for value in known.phones:
        digits = _NOT_DIGIT.sub("", value)
        if len(digits) >= _MIN_PHONE_DIGITS:
            yield PlaceholderKind.PHONE, _phone_pattern(digits)


def _words(value: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFC", value))


def _letters(word: str) -> str:
    """Слово шаблоном; «е» и «ё» — одна буква: «Королёв» пишут и «Королев»."""
    return "".join(
        "[её]" if char in "её" else "[ЕЁ]" if char in "ЕЁ" else re.escape(char) for char in word
    )


def _one_word(word: str) -> str:
    if len(word) >= _ANY_CASE_LENGTH:
        return rf"(?<!\w)(?i:{_letters(word)})(?!\w)"
    return rf"(?<!\w)(?:{_letters(word.capitalize())}|{_letters(word.upper())})(?!\w)"


def _in_order(words: list[str]) -> str:
    """Значение целиком: слова по порядку, между ними пробелы и знаки, регистр любой."""
    if len(words) == 1:
        return _one_word(words[0])
    sequence = r"[\W_]{1,3}".join(_letters(word) for word in words)
    return rf"(?<!\w)(?i:{sequence})(?!\w)"


def _person_pattern(words: list[str]) -> re.Pattern[str]:
    """Имя целиком — или любые его слова подряд: карточка хранит «Петрова Анна Сергеевна»,
    а письмо подписано «Анна Петрова». Инициал отдельно от имени — не имя."""
    single = "|".join(_one_word(word) for word in words if len(word) >= _MIN_NAME_WORD)
    whole = _in_order(words)
    if not single:
        return re.compile(whole)
    return re.compile(rf"{whole}|(?:{single})(?:[\s-]{{1,3}}(?:{single}))*")


def _phone_pattern(digits: str) -> re.Pattern[str]:
    prefix = r"(?:\+[ \t]?)?"
    if len(digits) == _MOBILE_DIGITS + 1 and digits[0] in "78":
        prefix, digits = rf"(?:{prefix}[78]{_GAP})?", digits[1:]
    return re.compile(rf"(?<!\d){prefix}{_GAP.join(digits)}(?!\d)")
