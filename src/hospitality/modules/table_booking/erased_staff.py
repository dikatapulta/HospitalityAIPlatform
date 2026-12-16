"""Имя стёртой учётки в бронях столика (spec 0097 §2.2) — шаг прохода ретеншна."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult

from hospitality.modules.table_booking.models import TableBooking
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def clear_erased_staff_names(user_ids: Collection[uuid.UUID]) -> int:
    """Обнулить «кто ответил» учёток `user_ids` в бронях текущего отеля; вернуть число строк.
    Под `tenant_context` вызывающего; идемпотентна."""
    async with session_scope() as session:
        result = await session.execute(
            update(TableBooking)
            .where(
                TableBooking.answered_by_user_id.in_(user_ids),
                TableBooking.answered_by_display_name.is_not(None),
            )
            .values(answered_by_display_name=None)
        )
    cleared = cast("CursorResult[Any]", result).rowcount or 0
    if cleared:
        logger.info("table_booking_staff_names_cleared", cleared=cleared)
    return cleared
