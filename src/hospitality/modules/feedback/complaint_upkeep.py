"""Сроки данных дела о жалобе: шаги прохода ретеншна (spec 0119 §9)."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any, cast

from sqlalchemy import or_, update
from sqlalchemy.engine import CursorResult

from hospitality.modules.feedback.models import Complaint
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_GUEST_DATA = (
    Complaint.text,
    Complaint.gist,
    Complaint.translation_ru,
    Complaint.contact,
    Complaint.measures,
    Complaint.outcome,
    Complaint.stay_id,
    Complaint.conversation_id,
)


async def clear_expired_texts(cutoff: datetime) -> int:
    """Обнулить слова, контакт и связь с гостем у дел старше `cutoff`; вернуть число дел.

    Причина, служба, тяжесть, место, времена и ответ гостя остаются для отчёта. Открытое
    дело не исключение — как заявка (spec 0032 §2). Идемпотентна (P-8); дописанное позже
    уходит следующим прогоном.
    """
    async with session_scope() as session:
        result = await session.execute(
            update(Complaint)
            .where(
                Complaint.created_at < cutoff,
                or_(*(column.is_not(None) for column in _GUEST_DATA)),
            )
            .values({column: None for column in _GUEST_DATA})
        )
    cleared = cast("CursorResult[Any]", result).rowcount or 0
    if cleared:
        logger.info("complaint_texts_cleared", cleared=cleared)
    return cleared


async def clear_erased_staff_names(user_ids: Collection[uuid.UUID]) -> int:
    """Обнулить «кто записал» учёток `user_ids` (spec 0105 §2.2); вернуть число дел."""
    async with session_scope() as session:
        result = await session.execute(
            update(Complaint)
            .where(
                Complaint.created_by_user_id.in_(user_ids),
                Complaint.created_by_display_name.is_not(None),
            )
            .values(created_by_display_name=None)
        )
    cleared = cast("CursorResult[Any]", result).rowcount or 0
    if cleared:
        logger.info("complaint_staff_names_cleared", cleared=cleared)
    return cleared
