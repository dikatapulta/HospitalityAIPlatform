"""Проверка казахского текста Welcome-тренинга (spec 0118 §8) — отметка spec 0116 §4.

Проверяют шаг целиком (карточки и вопросы) и дела первой недели одним листом. Таблица отметок
общая с кодексом: она держится за отпечаток пары текстов и не знает, чьи они. Снимает отметку
`translations.unmark_translation(digest)`.
"""

from __future__ import annotations

import uuid
from datetime import date

from hospitality.modules.mentor.translations import (
    ERR_MENTOR_TRANSLATION_UNAVAILABLE,
    TranslationCheckRead,
    _checks,
    store_check,
)
from hospitality.modules.mentor.welcome_course import WEEK_UNIT
from hospitality.modules.mentor.welcome_schemas import WelcomeTranslation
from hospitality.modules.mentor.welcome_store import require_course
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_WEEK_TITLE = "Первая неделя"


async def welcome_translations() -> list[WelcomeTranslation]:
    """Шаги по порядку и дела первой недели — с отметкой, если она стоит за этот текст."""
    async with session_scope() as session:
        _, course = await require_course(session)
        digests = course.pair_digests
        checks = await _checks(session, list(digests.values()))
    units = [(step.key, step.title) for step in course.steps]
    if course.tasks:
        units.append((WEEK_UNIT, _WEEK_TITLE))
    return [
        WelcomeTranslation(
            unit=unit,
            title=title,
            digest=digests.get(unit),
            check=checks.get(digests.get(unit, "")),
        )
        for unit, title in units
    ]


async def mark_welcome_translation(
    unit: str,
    *,
    digest: str,
    checked_on: date,
    checker_title: str,
    marked_by_user_id: uuid.UUID,
) -> TranslationCheckRead:
    """«Перевод проверен» по подписанному листу. Текст с тех пор сменился или переведён не
    целиком — ERR-MENTOR-010, как у статьи кодекса."""
    async with session_scope() as session:
        _, course = await require_course(session)
        if course.pair_digests.get(unit) != digest:
            logger.warning(
                "mentor_welcome_translation_check_refused",
                error_code=ERR_MENTOR_TRANSLATION_UNAVAILABLE,
                unit=unit,
            )
            raise AppError(
                code=ERR_MENTOR_TRANSLATION_UNAVAILABLE,
                message=f"Welcome unit {unit} text has changed or is not fully translated",
                status_code=409,
            )
        stored = await store_check(
            session,
            digest,
            checked_on=checked_on,
            checker_title=checker_title,
            marked_by_user_id=marked_by_user_id,
        )
    logger.info("mentor_welcome_translation_checked", unit=unit)
    return stored
