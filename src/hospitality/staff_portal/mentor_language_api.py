"""Действие «Русский · Қазақша» — язык занятия «Наставника» (spec 0116 §5; issue #1619).

Канон `mentor_flag_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`mentor.any_role` (любой уровень, docs/RBAC.md); раздел или казахский у отеля выключены — 404.
Выбор — только свой: `user_id` вошедшего. Скрипт — `static/mentor_language.js`.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from hospitality.modules.mentor import api as mentor_api
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import mentor, mentor_translation
from hospitality.staff_portal.browser import require_json_same_origin

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/mentor/language", tags=["staff-portal"])


class LanguageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: mentor_api.LearnerLanguage


@router.post("")
async def choose_language(request: Request, body: LanguageBody) -> LanguageBody:
    """Запомнить язык занятия; открытый вопрос остаётся на своём языке."""
    require_json_same_origin(request)
    staff = await mentor.any_role(request)
    config = await mentor.require_section(staff)
    if not mentor_translation.kazakh_on(config):
        raise HTTPException(status_code=404)
    await mentor_api.set_learner_language(staff.user_id, body.language)
    # Без `user_id` и без выбора: по `correlation_id` лог назвал бы язык сотрудника (PII_REGISTRY).
    logger.info("mentor_language_chosen")
    return body
