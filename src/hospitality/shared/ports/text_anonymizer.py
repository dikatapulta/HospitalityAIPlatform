"""Порт обезличивания текста (spec 0100 §10, ADR-030 п. 6, ADR-007).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` здесь, адаптеры —
`integrations/text_anonymizer/` (Fake обязателен), общий контрактный набор тестов
(`tests/test_text_anonymizer_port.py`), адаптер в порт кладёт только composition root
(`set_text_anonymizer`).

Письмо клиента уходит модели только обезличенным: вместо имён, названий и контактов —
метки вида `[ИМЯ_1]`. Таблица возврата остаётся у вызывающего, и `restore` ставит значения
на место меток в ответе модели. Порт не хранит и не пишет в журнал ни текста, ни таблицы;
о тенантах, согласиях и о том, включён ли режим, он не знает — это решает вызывающий.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field
from typing import Final, Protocol

# Письмо не обезличено — модели не ушло ничего: адаптер не ответил или Fake на живом контуре.
ERR_LETTER_NOT_ANONYMIZED: Final = "ERR-ANONYMIZER-001"

# Письмо целиком: предел текста письма порта почты (`mailbox.MAX_TEXT_LENGTH`).
MAX_ANONYMIZE_CHARS: Final = 200_000


class PlaceholderKind(enum.StrEnum):
    """Что скрыто за меткой. Значение — слово метки: его видят модель и менеджер."""

    PERSON = "ИМЯ"
    ORGANIZATION = "КОМПАНИЯ"
    EMAIL = "ПОЧТА"
    PHONE = "ТЕЛЕФОН"
    BIN_IIN = "БИН_ИИН"


PLACEHOLDER: Final = re.compile(rf"\[(?:{'|'.join(PlaceholderKind)})_[1-9][0-9]*\]")


def build_placeholder(kind: PlaceholderKind, number: int) -> str:
    """Метка: `[ИМЯ_1]`."""
    return f"[{kind.value}_{number}]"


class TextAnonymizerUnavailableError(RuntimeError):
    """Обезличиватель не ответил. Текста нет — ни обезличенного, ни исходного: вызывающий
    модели ничего не отправляет. В сообщении — класс причины, без содержимого письма."""


class TextAnonymizerNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


@dataclass(frozen=True)
class KnownValues:
    """Что известно из карточки запроса. Пустые строки допустимы — поле карточки не заполнено.

    Значения — ПД: в `repr` не попадают, чтобы случайный лог объекта их не унёс.
    """

    people: tuple[str, ...] = field(default=(), repr=False)
    organizations: tuple[str, ...] = field(default=(), repr=False)
    emails: tuple[str, ...] = field(default=(), repr=False)
    phones: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Replacement:
    """Строка таблицы возврата: метка и значение, как оно впервые написано в тексте."""

    placeholder: str
    kind: PlaceholderKind
    original: str = field(repr=False)


@dataclass(frozen=True)
class Anonymized:
    """Текст с метками и таблица возврата. Проверяет себя при создании: у каждой строки
    таблицы своя метка нужного вида, непустое значение, и метка есть в тексте."""

    # И обезличенный текст в `repr` не попадает: пропущенное имя не должно уйти в журнал.
    text: str = field(repr=False)
    replacements: tuple[Replacement, ...] = ()

    def __post_init__(self) -> None:
        placed = set(PLACEHOLDER.findall(self.text))
        seen: set[str] = set()
        for item in self.replacements:
            if not item.placeholder.startswith(f"[{item.kind.value}_") or not item.original:
                raise ValueError(f"replacement {item.placeholder} does not match its kind or value")
            if item.placeholder in seen or item.placeholder not in placed:
                raise ValueError(f"placeholder {item.placeholder} is repeated or not in the text")
            seen.add(item.placeholder)

    def restore(self, text: str) -> str:
        """Вернуть значения на место меток — в ответе модели или в самом тексте. Метка, которой
        в таблице нет (модель её выдумала или так написал клиент), остаётся как есть: её увидит
        менеджер. Проход один: метка внутри возвращённого значения второй раз не раскрывается."""
        originals = {item.placeholder: item.original for item in self.replacements}
        return PLACEHOLDER.sub(lambda match: originals.get(match.group(), match.group()), text)


def validate_anonymize_text(text: str) -> str:
    """Предел длины; адаптеры зовут это первым. Длиннее — `ValueError`: текст, проверенный
    не целиком, отдавать нельзя, а что из письма отбросить, решает вызывающий."""
    if len(text) > MAX_ANONYMIZE_CHARS:
        raise ValueError(f"text is longer than {MAX_ANONYMIZE_CHARS} characters: cut it first")
    return text


class TextAnonymizerPort(Protocol):
    """Обезличивание текста.

    Контракт (общие тесты — `tests/test_text_anonymizer_port.py`):
    - `anonymize(text, known)` — текст, где вместо значений из `known` и вместо любой почты,
      телефона и БИН/ИИН стоят метки, и таблица возврата. Регистр, «ё» вместо «е» и запись
      телефона через «8» или «+7» значение не прячут;
    - даты, суммы, число гостей и номеров остаются: по ним модель отвечает на вопросы;
    - одно значение — одна метка, разные значения — разные; номера — с единицы в каждом
      вызове: адаптер между вызовами ничего не помнит;
    - метка, уже написанная в исходном тексте, для значения не берётся;
    - `restore(result.text)` — исходный текст (в форме Unicode NFC); значение, которое в тексте
      написано по-разному, возвращается так, как написано впервые;
    - текст длиннее `MAX_ANONYMIZE_CHARS` — `ValueError`;
    - адаптер не справился — `TextAnonymizerUnavailableError`, а не исходный текст;
    - ни текст, ни значения не попадают в журнал и в сообщения исключений;
    - `check` — health адаптера (FOUNDATION §8 правило 1): `True`, если готов обезличивать.
    """

    backend: str

    async def anonymize(self, text: str, known: KnownValues) -> Anonymized: ...

    async def check(self) -> bool: ...


_text_anonymizer: TextAnonymizerPort | None = None


def set_text_anonymizer(text_anonymizer: TextAnonymizerPort | None) -> None:
    """Положить адаптер процесса; None — на контуре его нет. Зовёт только composition root
    (и тесты)."""
    global _text_anonymizer
    _text_anonymizer = text_anonymizer


def get_text_anonymizer() -> TextAnonymizerPort:
    """Адаптер процесса; не положен — `TextAnonymizerNotConfiguredError`."""
    if _text_anonymizer is None:
        raise TextAnonymizerNotConfiguredError(
            "text anonymizer is not configured: composition root must call set_text_anonymizer()"
        )
    return _text_anonymizer


def text_anonymizer_or_none() -> TextAnonymizerPort | None:
    """То же без исключения: None — письма на этом контуре не обезличить, режима по тексту
    письма нет."""
    return _text_anonymizer
