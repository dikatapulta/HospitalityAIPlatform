"""Черновик ответа на отзыв с площадки (spec 0111 §4, этап 1; #1658).

Один вызов `complete_whole(purpose="reviews")` с промптом `review_reply_v2`: отзыв, площадка с её
правилами, оценка, «что уже сделано» и настройки отеля → текст ответа. Это предложение
сотруднику: правит, копирует и публикует он (P-9, NG-4), здесь ничего не хранится и не
отправляется. Запрос один на кабинет и на evals (`ai/evals/review_reply.py`).

Что ставит программа, а не модель: подпись отеля на языке ответа и строку «как связаться» — там,
где её пускают правила площадки (`PLATFORM_RULES`). Модель их не видит и поэтому не исказит.

Модели не уходят имя и логин сотрудника; поля для имени автора отзыва нет (§5). Номер карты в
тексте маскируется (NG-3). Отзыв написал посторонний человек: угловые скобки всех вставленных
текстов экранированы, чтобы строка отзыва не закрыла свой блок и не стала указанием (sec#35).

Ошибки шлюза уходят вызывающему: ERR-AI-002 (бюджет `reviews`), ERR-AI-006 (модель не задана),
ERR-AI-001/003 (провайдер), ERR-AI-007 (ответ оборван и после повтора, или модель отказалась).
Пустой ответ — ERR-AI-003, длиннее предела площадки — ERR-AI-007.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from html import escape
from typing import Final, Literal

from hospitality.ai.gateway import api as gateway
from hospitality.ai.prompts import load_prompt
from hospitality.platform.review_replies_config import ReviewRepliesConfig
from hospitality.shared.alphabet import has_cyrillic
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_review_reply_draft
from hospitality.shared.pii import mask_payment_card_numbers

logger = get_logger(module=__name__)

PROMPT_NAME: Final = "review_reply_v2"
# 3–5 предложений — до ≈ 400 токенов и на казахском. Мышление выключено (`thinking_off`): у
# Sonnet 5 оно тратит тот же лимит (#1256), а цена черновика spec 0111 §4 посчитана без него.
MAX_TOKENS: Final = 700
REVIEW_MAX_CHARS: Final = 4000
NOTE_MAX_CHARS: Final = 500
# Прежний черновик для «Другого варианта» — не длиннее самого длинного ответа площадки.
PREVIOUS_MAX_CHARS: Final = 4096

ReplyLanguage = Literal["ru", "kk", "en"]


class ReviewPlatform(enum.StrEnum):
    """Площадка, где оставлен отзыв (spec 0111 §4)."""

    BOOKING = "booking"
    GOOGLE = "google"
    TWOGIS = "twogis"
    YANDEX = "yandex"
    OSTROVOK = "ostrovok"
    TRIPADVISOR = "tripadvisor"
    OTHER = "other"


@dataclass(frozen=True)
class PlatformRules:
    """Правила ответа площадки (spec 0111 §2, источники — там же).

    `rules` видит модель; остальное держит программа: предел длины, шкала оценки, язык ответа и
    пускает ли площадка контакты отеля и ссылки.
    """

    title: str
    rating_max: int
    rules: tuple[str, ...] = ()
    max_chars: int | None = None
    max_bytes: int | None = None
    russian_only: bool = False
    contacts_allowed: bool = True
    links_allowed: bool = True

    def fits(self, text: str) -> bool:
        return (self.max_chars is None or len(text) <= self.max_chars) and (
            self.max_bytes is None or len(text.encode("utf-8")) <= self.max_bytes
        )


PLATFORM_RULES: Final[dict[ReviewPlatform, PlatformRules]] = {
    ReviewPlatform.BOOKING: PlatformRules("Booking.com", rating_max=10),
    ReviewPlatform.GOOGLE: PlatformRules("Google", rating_max=5, max_bytes=4096),
    ReviewPlatform.TWOGIS: PlatformRules(
        "2ГИС",
        rating_max=5,
        rules=("no insults", "do not ask the author to move to private messages"),
    ),
    ReviewPlatform.YANDEX: PlatformRules(
        "Яндекс",
        rating_max=5,
        rules=(
            "no links",
            "no words in capital letters, no Russian written in Latin letters",
            "no emoji, no repeated exclamation marks",
        ),
        max_chars=2500,
        russian_only=True,
        links_allowed=False,
    ),
    ReviewPlatform.OSTROVOK: PlatformRules(
        "Ostrovok",
        rating_max=10,
        rules=(
            "no contacts of the hotel",
            "no promotions and no loyalty programme",
            "do not name other companies",
            "no personal data of the guest",
        ),
        contacts_allowed=False,
    ),
    ReviewPlatform.TRIPADVISOR: PlatformRules("Tripadvisor", rating_max=5),
    ReviewPlatform.OTHER: PlatformRules("another review site", rating_max=10),
}

_LINK: Final = re.compile(r"https?://|www\.", re.IGNORECASE)
_KAZAKH_LETTER: Final = re.compile("[әғқңөұүһі]", re.IGNORECASE)
_LETTER: Final = re.compile(r"[^\W\d_]")
# Казахских букв в казахском тексте — каждая шестая-седьмая; «Қазақстан» внутри русского
# ответа этой доли не даёт.
_KAZAKH_SHARE: Final = 0.05


def reply_language(text: str) -> ReplyLanguage:
    """Язык готового ответа — для подписи. Модель пишет только на трёх языках, поэтому букв
    хватает: казахские — казахский, иная кириллица — русский, остальное — английский."""
    if not has_cyrillic(text):
        return "en"
    letters = len(_LETTER.findall(text))
    return "kk" if len(_KAZAKH_LETTER.findall(text)) > letters * _KAZAKH_SHARE else "ru"


def _data(text: str) -> str:
    """Чужой текст внутрь блока: без номеров карт и без своих тегов."""
    return escape(mask_payment_card_numbers(text.strip()), quote=False)


def _bullets(lines: tuple[str, ...], empty: str) -> str:
    return "\n".join(f"- {line}" for line in lines or (empty,))


def _without_tail(text: str, settings: ReviewRepliesConfig) -> str:
    """Текст без подписи и контакта отеля в конце: их ставит программа. Нужен дважды — у
    прежнего черновика перед «Другим вариантом» (модель их не видит) и у ответа, где модель
    подписалась сама: второй подписи и второго телефона не будет."""
    sign = settings.signature
    text = text.strip()
    for tail in (sign.ru, sign.kk, sign.en, settings.contact_line):
        text = text.removesuffix(tail or "").rstrip()
    return text


def build_request(
    review_text: str,
    platform: ReviewPlatform,
    rating: int | None,
    staff_note: str | None,
    settings: ReviewRepliesConfig,
    *,
    previous: str | None = None,
) -> gateway.LlmRequest:
    """Запрос черновика — один на кабинет и на evals; `previous` — «Другой вариант»."""
    rules = PLATFORM_RULES[platform]
    language = "Russian only (site rule)" if rules.russian_only else "the language of the review"
    parts = [
        "<task>\n"
        f"Site: {rules.title}\n"
        f"Guest's rating: {f'{rating} of {rules.rating_max}' if rating else 'not given'}\n"
        f"Language: {language}\n"
        f"Site rules:\n{_bullets(rules.rules, 'none beyond the general ones')}\n"
        f"Hotel's bans:\n{_bullets(tuple(_data(line) for line in settings.forbidden), 'none')}\n"
        "</task>"
    ]
    if settings.samples:
        samples = "\n".join(
            f"<sample>\n<sample_review>\n{_data(sample.review)}\n</sample_review>\n"
            f"<sample_reply>\n{_data(sample.reply)}\n</sample_reply>\n</sample>"
            for sample in settings.samples
        )
        parts.append(f"<samples>\n{samples}\n</samples>")
    parts.append(f"<review>\n{_data(review_text)}\n</review>")
    if staff_note and staff_note.strip():
        parts.append(f"<staff_note>\n{_data(staff_note)}\n</staff_note>")
    if previous and (draft := _without_tail(previous, settings)):
        parts.append(f"<previous_reply>\n{_data(draft)}\n</previous_reply>")
    return gateway.LlmRequest(
        system=load_prompt(PROMPT_NAME),
        messages=[gateway.LlmMessage(role="user", content="\n".join(parts))],
        max_tokens=MAX_TOKENS,
        thinking_off=True,
        purpose="reviews",
    )


def finish_reply(answer: str, platform: ReviewPlatform, settings: ReviewRepliesConfig) -> str:
    """Ответ модели → текст для площадки: контакт отеля, где он разрешён, и подпись."""
    rules = PLATFORM_RULES[platform]
    text = _without_tail(answer, settings)
    signature: str = getattr(settings.signature, reply_language(text))
    contact = settings.contact_line
    allowed = rules.contacts_allowed and (
        rules.links_allowed or not (contact and _LINK.search(contact))
    )
    return "\n\n".join(part for part in (text, contact if allowed else None, signature) if part)


async def draft_review_reply(
    review_text: str,
    platform: ReviewPlatform,
    rating: int | None,
    staff_note: str | None,
    settings: ReviewRepliesConfig,
    *,
    previous: str | None = None,
    provider: gateway.LlmProvider | None = None,
) -> str:
    """Черновик ответа на отзыв. Внутри `tenant_context` (бюджет отеля, P-4)."""
    request = build_request(review_text, platform, rating, staff_note, settings, previous=previous)
    # Без текстов отзыва, заметки и ответа (P-10, spec 0111 §4): только размеры.
    facts = {
        "platform": platform.value,
        "rating": rating,
        "chars_in": len(review_text),
        "note_chars": len(staff_note or ""),
        "another": previous is not None,
    }
    try:
        text = await _reply(request, platform, settings, provider)
    except AppError as error:
        record_review_reply_draft(platform.value, "error")
        logger.warning("review_reply_failed", error_code=error.code, **facts)
        raise
    record_review_reply_draft(platform.value, "ok")
    logger.info("review_reply_done", chars_out=len(text), **facts)
    return text


async def _reply(
    request: gateway.LlmRequest,
    platform: ReviewPlatform,
    settings: ReviewRepliesConfig,
    provider: gateway.LlmProvider | None,
) -> str:
    response = await gateway.complete_whole(request, provider=provider)
    if not response.text.strip():
        raise AppError(
            code=gateway.ERR_AI_PROVIDER_ERROR,
            message="Model returned an empty answer",
            status_code=502,
        )
    text = finish_reply(response.text, platform, settings)
    if not PLATFORM_RULES[platform].fits(text):
        # Площадка такой ответ не примет — отдавать его сотруднику незачем.
        raise AppError(
            code=gateway.ERR_AI_INCOMPLETE_ANSWER,
            message="Reply does not fit the platform limit",
            status_code=502,
        )
    return text
