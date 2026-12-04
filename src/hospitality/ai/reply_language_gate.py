"""Рубеж языка ответа гостю (spec 0089, issue #1250).

Правило «отвечай на языке гостя» живёт в промпте и держит его не всегда: язык
реплики тянется за русским справочником отеля и блоками хода (прогон 02.12.2026 —
англичанину по-русски 19 ходов из 62 в режиме консультаций). Здесь рубеж, который
от удачи формулировки не зависит: готовая реплика хода сверяется по алфавиту с
сообщением гостя, и несовпавшая уходит отдельным однозадачным вызовом шлюза —
переписать её на языке гостя (урок бага #71: одна задача и один целевой язык на
вызов переводятся надёжно, `translation.py`).

Переписывается только текст: к этому моменту ход уже мог создать заявку или
выбрать эскалацию, и повторять инструменты нельзя. Сбой рубежа — исходная реплика:
ответ не на своём языке лучше молчания, а деградация после исполненного действия
соврала бы.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import Deadline, LlmMessage, LlmProvider, LlmRequest
from hospitality.ai.prompts import load_prompt
from hospitality.shared.alphabet import (
    MIN_LETTERS,
    MIN_SHARE,
    Alphabet,
    alphabet_share,
    dominant_alphabet,
    word_majority,
)
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_guest_reply_language_rewrite

logger = get_logger(module=__name__)

# Версия — в имени файла (§7.5).
PROMPT_NAME: Final = "guest_reply_language_v1"

# Модель иногда повторяет теги данных вокруг ответа; гостю они не нужны.
_REPLY_OPEN: Final = "<reply>"
_REPLY_CLOSE: Final = "</reply>"


@dataclass(frozen=True)
class Rewrite:
    """Итог рубежа: реплика гостю и цена вызова (0 — вызов не состоялся)."""

    text: str
    cost_usd: Decimal


def needs_rewrite(guest_text: str, reply_text: str) -> Alphabet | None:
    """Алфавит гостя, если реплика написана не им; иначе None.

    Алфавит гостя — `_guest_alphabet`. Кириллицу гостя рубеж не трогает: русский и
    казахский — языки отеля, утечка идёт к ним, а подмену ru↔kk алфавит не видит
    (spec 0089 §2). Реплика «не алфавитом гостя» — им написано меньше `MIN_SHARE`
    её букв; реплика без букв («305 ✅») не сверяется. Русский и казахский
    латиницей по алфавиту не отличить: рубеж срабатывает, а язык решает модель
    рубежа и возвращает верный кириллический ответ как есть.
    """
    guest = _guest_alphabet(guest_text)
    if guest is None or guest is Alphabet.CYRILLIC:
        return None
    share = alphabet_share(reply_text, guest)
    if share is None or share >= MIN_SHARE:
        return None
    return guest


def _guest_alphabet(guest_text: str) -> Alphabet | None:
    """Алфавит гостя: порог счётчика языка, а смешанная реплика — по словам (#1284).

    Порог счётчика (`shared/alphabet.py`) — 10+ букв и 80 % одним алфавитом:
    короткое «ok» или «wifi» алфавита не решает. «What time is завтрак?» под порог
    не проходит — латиницы 59 % букв, — и ответ по-русски уходил без сверки (живые
    прогоны 03.12: 17 из 60). Такая реплика — латиница, если латиницей написано
    больше половины слов. Ложное срабатывание («Можно late check-out?») стоит одного
    вызова: язык решает модель рубежа и русский ответ вернёт как есть. Счётчик
    `channels/common/reply_language.py` второго мнения не имеет и смесь не сверяет.
    """
    guest = dominant_alphabet(guest_text, min_letters=MIN_LETTERS, min_share=MIN_SHARE)
    if guest is not None:
        return guest
    if word_majority(guest_text, min_letters=MIN_LETTERS) is Alphabet.LATIN:
        return Alphabet.LATIN
    return None


def build_request(guest_text: str, reply_text: str) -> LlmRequest:
    """Запрос рубежа: указания — в системной части, гость и реплика — данными (§7.6)."""
    content = (
        f"<guest_message>\n{guest_text}\n</guest_message>\n\n"
        f"{_REPLY_OPEN}\n{reply_text}\n{_REPLY_CLOSE}"
    )
    return LlmRequest(
        messages=[LlmMessage(role="user", content=content)],
        system=load_prompt(PROMPT_NAME),
    )


async def in_guest_language(
    guest_text: str,
    reply_text: str,
    *,
    provider: LlmProvider | None = None,
    deadline: Deadline | None = None,
) -> Rewrite | None:
    """Реплика на языке гостя; None — сверка перевода не требует (вызова не было).

    `provider` и `deadline` — те же, что у хода (spec 0055: рубеж живёт в остатке
    потолка хода). Не бросает: любой сбой — исходная реплика и WARNING
    `guest_reply_language_rewrite_failed`. Тексты в лог не пишутся (PII_REGISTRY).
    """
    guest_alphabet = needs_rewrite(guest_text, reply_text)
    if guest_alphabet is None:
        return None
    try:
        response = await gateway.complete_whole(
            build_request(guest_text, reply_text), provider=provider, deadline=deadline
        )
    except AppError as error:
        # Бюджет, потолок хода, отказ провайдера — шлюз уже записал вызов в журнал.
        return _failed(reply_text, guest_alphabet, Decimal(0), reason=error.code)
    except Exception:
        # Реплика уже собрана, действие хода, может быть, исполнено: дефект рубежа
        # не вправе превратить ход в деградацию — трейсбек в лог, гостю исходная.
        logger.warning(
            "guest_reply_language_rewrite_failed",
            guest_alphabet=guest_alphabet.value,
            reason="unexpected",
            exc_info=True,
        )
        record_guest_reply_language_rewrite("failed")
        return Rewrite(text=reply_text, cost_usd=Decimal(0))
    text = _strip_reply_tags(response.text.strip())
    if not text:
        return _failed(reply_text, guest_alphabet, response.cost_usd, reason="empty")
    changed = text != reply_text.strip()
    record_guest_reply_language_rewrite("rewritten" if changed else "unchanged")
    logger.info(
        "guest_reply_language_rewritten",
        guest_alphabet=guest_alphabet.value,
        changed=changed,
        cost_usd=str(response.cost_usd),
    )
    return Rewrite(text=text if changed else reply_text, cost_usd=response.cost_usd)


def _failed(
    reply_text: str, guest_alphabet: Alphabet, cost_usd: Decimal, *, reason: str
) -> Rewrite:
    logger.warning(
        "guest_reply_language_rewrite_failed", guest_alphabet=guest_alphabet.value, reason=reason
    )
    record_guest_reply_language_rewrite("failed")
    return Rewrite(text=reply_text, cost_usd=cost_usd)


def _strip_reply_tags(text: str) -> str:
    if text.startswith(_REPLY_OPEN) and text.endswith(_REPLY_CLOSE):
        return text[len(_REPLY_OPEN) : -len(_REPLY_CLOSE)].strip()
    return text
