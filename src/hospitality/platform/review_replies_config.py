"""Настройка раздела «Ответы на отзывы» отеля (spec 0111 §4, #1658).

Данные тенанта (P-11, NG-7): включён ли раздел, чем подписан ответ, чего в нём не писать, на
какие прежние ответы отеля похож тон и как с отелем связаться. Поле
`TenantConfig.review_replies`; отдельный файл, а не ещё один класс в `config_schema.py` (#340).
Флаг `enabled` ставит суперадмин на «Разделах отеля», остальное — менеджер отеля на вкладке
«Настройки» раздела; в профиле отеля поля нет — онбординг переносит (класс #177).

Подпись и строку «как связаться» в ответ ставит программа, запреты и образцы видит модель
(`ai/review_reply.py`).
"""

from __future__ import annotations

from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_FORBIDDEN: Final = 10
MAX_FORBIDDEN_CHARS: Final = 200
MAX_SAMPLES: Final = 5
# Образец едет в каждый запрос к модели: пять пар по 2 000 знаков — уже дороже самого отзыва.
MAX_SAMPLE_CHARS: Final = 1000
MAX_SIGNATURE_CHARS: Final = 100
MAX_CONTACT_LINE_CHARS: Final = 200


class ReviewSignature(BaseModel):
    """Подпись под ответом на языке ответа; умолчание — слово основателя 28.12.2026."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ru: str = Field(default="Администрация отеля", min_length=1, max_length=MAX_SIGNATURE_CHARS)
    kk: str = Field(default="Қонақүй әкімшілігі", min_length=1, max_length=MAX_SIGNATURE_CHARS)
    en: str = Field(default="Hotel management", min_length=1, max_length=MAX_SIGNATURE_CHARS)


class ReviewSample(BaseModel):
    """Удачный ответ отеля на отзыв — образец тона."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    review: str = Field(min_length=1, max_length=MAX_SAMPLE_CHARS)
    reply: str = Field(min_length=1, max_length=MAX_SAMPLE_CHARS)


class ReviewReplySettings(BaseModel):
    """Настройки менеджера — тело «Сохранить» и часть конфига отеля."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    signature: ReviewSignature = ReviewSignature()
    # «Чего не писать» — поверх общих запретов промпта.
    forbidden: tuple[str, ...] = Field(default=(), max_length=MAX_FORBIDDEN)
    samples: tuple[ReviewSample, ...] = Field(default=(), max_length=MAX_SAMPLES)
    # «Как связаться» — перед подписью, где правила площадки это позволяют; `None` — нет.
    contact_line: str | None = Field(default=None, max_length=MAX_CONTACT_LINE_CHARS)

    @field_validator("forbidden")
    @classmethod
    def _forbidden_must_be_short_lines(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for line in value:
            if not line or len(line) > MAX_FORBIDDEN_CHARS or "\n" in line:
                raise ValueError(
                    f"review_replies.forbidden: one line of 1..{MAX_FORBIDDEN_CHARS} chars"
                )
        return value

    @field_validator("contact_line")
    @classmethod
    def _blank_contact_line_is_none(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def _no_nul(self) -> Self:
        # NUL Postgres в JSONB не хранит: без отказа здесь «Сохранить» отвечало бы 500.
        sign = self.signature
        texts = [sign.ru, sign.kk, sign.en, self.contact_line or "", *self.forbidden]
        for sample in self.samples:
            texts += (sample.review, sample.reply)
        if any("\x00" in text for text in texts):
            raise ValueError("review_replies: NUL character")
        return self


class ReviewRepliesConfig(ReviewReplySettings):
    """Настройка раздела; `enabled` — раздел у отеля есть."""

    enabled: bool = False
