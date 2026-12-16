"""Стёртая учётка в хаускипинге (spec 0097 §2.2) — шаг прохода ретеншна.

Снимки имён на шести шагах пути номера обнуляются, строки раздачи этажей удаляются.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, cast

from sqlalchemy import delete, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.sql import Executable

from hospitality.modules.housekeeping.models import FloorAssignment, RoomTurnover
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_SNAPSHOTS = (
    (RoomTurnover.reported_by_user_id, RoomTurnover.reported_by_display_name),
    (RoomTurnover.inspected_by_user_id, RoomTurnover.inspected_by_display_name),
    (RoomTurnover.cleaning_started_by_user_id, RoomTurnover.cleaning_started_by_display_name),
    (RoomTurnover.cleaned_by_user_id, RoomTurnover.cleaned_by_display_name),
    (RoomTurnover.accepted_by_user_id, RoomTurnover.accepted_by_display_name),
    (RoomTurnover.cancelled_by_user_id, RoomTurnover.cancelled_by_display_name),
)


async def clear_erased_staff_names(user_ids: Collection[uuid.UUID]) -> int:
    """Обнулить снимки имён учёток `user_ids` на путях номеров и удалить их этажи в текущем
    отеле; вернуть число правок. Под `tenant_context` вызывающего; идемпотентна."""
    statements: list[Executable] = [
        update(RoomTurnover)
        .where(user_column.in_(user_ids), name_column.is_not(None))
        .values({name_column: None})
        for user_column, name_column in _SNAPSHOTS
    ]
    statements.append(delete(FloorAssignment).where(FloorAssignment.user_id.in_(user_ids)))
    cleared = 0
    async with session_scope() as session:
        for statement in statements:
            cleared += cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0
    if cleared:
        logger.info("housekeeping_staff_names_cleared", cleared=cleared)
    return cleared
