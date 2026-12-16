"""Имя стёртой учётки в документах (spec 0105 §2.2) — шаг прохода ретеншна.

«Проверено» у запроса реквизитов и «сформировал» у черновика АВР; свой срок (90 дней от
запроса, spec 0049 §3, spec 0086 Р-6) обнуляет их и так — этот шаг нужен, когда срок отеля
до обезличивания короче.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult

from hospitality.modules.documents.models import ActRequest, WorkCompletionAct
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def clear_erased_staff_names(user_ids: Collection[uuid.UUID]) -> int:
    """Обнулить снимки имён учёток `user_ids` в документах текущего отеля; вернуть число
    строк. Под `tenant_context` вызывающего; идемпотентна."""
    async with session_scope() as session:
        checked = await session.execute(
            update(ActRequest)
            .where(
                ActRequest.checked_by_user_id.in_(user_ids),
                ActRequest.checked_by_display_name.is_not(None),
            )
            .values(checked_by_display_name=None)
        )
        created = await session.execute(
            update(WorkCompletionAct)
            .where(
                WorkCompletionAct.created_by_user_id.in_(user_ids),
                WorkCompletionAct.created_by_display_name.is_not(None),
            )
            .values(created_by_display_name=None)
        )
    cleared = sum(cast("CursorResult[Any]", result).rowcount or 0 for result in (checked, created))
    if cleared:
        logger.info("document_staff_names_cleared", cleared=cleared)
    return cleared
