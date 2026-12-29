"""JSON-действия «Ответов на отзывы» (spec 0111 §4; #1658): черновик, настройки, доступ.

Канон — `memos_format_api.py`: CSRF-щит, личность, раздел (404) и отметка согласия на Anthropic
(403 ERR-AUTH-003) — до вызова шлюза; модель не задана — ERR-AI-006 (503) от шлюза, до
провайдера. Ответ — только предложение: сохраняет и публикует сотрудник сам, на площадке (P-9).
Ошибки шлюза уходят конвертом с кодом (ERR-AI-001/002/003/006/007), текст сотруднику по коду
выбирает `static/reviews.js`. В логах — без текстов.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Self

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.ai import review_reply
from hospitality.ai.gateway import api as gateway
from hospitality.ai.review_reply import PLATFORM_RULES, ReviewPlatform
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.review_replies_config import ReviewReplySettings
from hospitality.platform.staff_reviews_access import set_member_reviews_access
from hospitality.staff_portal import queue, reviews
from hospitality.staff_portal.browser import require_json_same_origin

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)
_OK: Final = {"ok": True}


def get_review_reply_provider() -> gateway.LlmProvider | None:
    """Боевой провайдер шлюза (None — по модели назначения); тесты подменяют его
    Fake-адаптером (ADR-007)."""
    return None


ReplyProvider = Annotated[gateway.LlmProvider | None, Depends(get_review_reply_provider)]


class DraftBody(BaseModel):
    """Поля экрана; `previous` — черновик, вместо которого просят «Другой вариант»."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    review: str = Field(min_length=1, max_length=review_reply.REVIEW_MAX_CHARS)
    platform: ReviewPlatform
    rating: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=review_reply.NOTE_MAX_CHARS)
    previous: str | None = Field(default=None, max_length=review_reply.PREVIOUS_MAX_CHARS)

    @field_validator("note", "previous")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def _rating_fits_the_platform(self) -> Self:
        if self.rating is not None and self.rating > PLATFORM_RULES[self.platform].rating_max:
            raise ValueError("оценка больше шкалы площадки")
        return self


@router.post("/reviews/draft", summary="Черновик ответа на отзыв (spec 0111 §4)")
async def draft_reply(request: Request, body: DraftBody, provider: ReplyProvider) -> dict[str, str]:
    _, config = await reviews.draft_action(request)
    text = await review_reply.draft_review_reply(
        body.review,
        body.platform,
        body.rating,
        body.note,
        config.review_replies,
        previous=body.previous,
        provider=provider,
    )
    return {"text": text}


@router.post("/reviews/settings", summary="Настройки ответов на отзывы — менеджер (spec 0111 §4)")
async def save_review_settings(request: Request, body: ReviewReplySettings) -> dict[str, bool]:
    """Настройки целиком; флаг раздела ставит только суперадмин на «Разделах отеля»."""
    staff = await reviews.settings_action(request)
    await reviews.save_settings(staff, body)
    return _OK


class ReviewsAccessBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access: bool


@router.post(
    "/team/members/{user_id}/reviews-access",
    summary="Менеджер отеля: дать или снять доступ к «Ответам на отзывы» (spec 0111 §4)",
)
async def set_team_member_reviews_access(
    request: Request, user_id: uuid.UUID, body: ReviewsAccessBody
) -> dict[str, bool]:
    """Раздел выключен — дать нельзя (404), снять можно. Суперадмину — ERR-AUTH-013, чужому —
    ERR-AUTH-008."""
    require_json_same_origin(request)
    context = await _manager_role(request)
    if body.access and not reviews.section_on(await queue.tenant_config(context)):
        raise HTTPException(status_code=404)
    await set_member_reviews_access(
        user_id, context.tenant_id, access=body.access, actor=context.actor()
    )
    return _OK
