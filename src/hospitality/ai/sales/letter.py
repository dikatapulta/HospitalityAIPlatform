"""Письмо клиента перед моделью: обезличить и отрезать лишнее (spec 0100 §10, ADR-030 п. 6; #1530).

Текст письма уходит модели только через порт `TextAnonymizerPort`: вместо имён, названий и
контактов — метки вида [ИМЯ_1]. Известное порту — стороны сделки и адреса письма из модуля, имена
сотрудников и название отеля. Обезличиватель не ответил — ERR-ANONYMIZER-001 и вызова модели нет:
исходного текста вместо обезличенного не бывает. Значения на место меток возвращает `draft.py`
в ответе модели.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Final

from hospitality.modules.sales import api as sales_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_letter_anonymized
from hospitality.shared.ports.text_anonymizer import (
    ERR_LETTER_NOT_ANONYMIZED,
    MAX_ANONYMIZE_CHARS,
    Anonymized,
    KnownValues,
    TextAnonymizerUnavailableError,
    get_text_anonymizer,
)

logger = get_logger(module=__name__)

# Модель читает начало письма: дальше — обычно цитаты прежней переписки. Режется уже
# обезличенный текст: разрез посреди имени или телефона оставил бы их половину открытой.
MAX_LETTER_CHARS: Final = 8000
# «<» клиента не закроет блок <letter>, «{» не станет местом, которое заполняет программа.
_MARKUP: Final = str.maketrans("<>{}", "‹›()")


@dataclass(frozen=True)
class SafeLetter:
    """Письмо, каким его видит модель, и таблица возврата."""

    text: str
    # Длинное письмо: конца модель не видела.
    cut: bool
    anonymized: Anonymized = field(repr=False)

    def value_of(self, placeholder: str) -> str | None:
        """Что стояло на месте метки (регистр модель могла сменить); метки в письме не было —
        None."""
        written = placeholder.upper()
        value = self.anonymized.restore(written)
        return None if value == written else value


async def anonymize_letter(
    letter: sales_api.ClientLetter,
    known: KnownValues,
    *,
    people: tuple[str, ...],
    hotel: str,
) -> SafeLetter:
    """Обезличить тему и текст. `known` — стороны сделки (`DraftCard.known`), `people` —
    сотрудники отеля: клиент обращается к ним по имени."""
    everyone = replace(
        known,
        people=(*known.people, *people),
        organizations=(*known.organizations, hotel),
        emails=(*known.emails, *letter.addresses),
    )
    source = f"Тема: {letter.subject.strip()}\n\n{letter.text.strip()}"
    try:
        result = await get_text_anonymizer().anonymize(source[:MAX_ANONYMIZE_CHARS], everyone)
    except TextAnonymizerUnavailableError as error:
        record_sales_letter_anonymized("failed")
        # Без текста и значений: причина — класс, который назвал адаптер.
        logger.warning(
            "sales_letter_not_anonymized",
            error_code=ERR_LETTER_NOT_ANONYMIZED,
            reason=str(error),
        )
        raise AppError(
            code=ERR_LETTER_NOT_ANONYMIZED,
            message="Client letter is not anonymized, nothing was sent to the model",
            status_code=503,
        ) from None
    record_sales_letter_anonymized("done")
    text = _head(result.text)
    logger.info(
        "sales_letter_anonymized",
        chars_in=len(source),
        chars_out=len(text),
        placeholders=len(result.replacements),
    )
    return SafeLetter(text.translate(_MARKUP), cut=len(text) < len(result.text), anonymized=result)


def _head(text: str) -> str:
    """Начало письма до пробела: метка пробелов не содержит и пополам не режется."""
    if len(text) <= MAX_LETTER_CHARS:
        return text
    head = text[: MAX_LETTER_CHARS + 1]
    for index in range(MAX_LETTER_CHARS, MAX_LETTER_CHARS // 2, -1):
        if head[index].isspace():
            return head[:index]
    return head[:MAX_LETTER_CHARS]
