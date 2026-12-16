"""Имена стёртой учётки в заявках (spec 0105 §2.2, §2.4) — шаг прохода ретеншна.

Снимки «взял / закрыл / оплатил / направлена» обнуляются у заявок без удержания: пока
`staff_names_hold_until` в будущем (открытый спор с гостем), имена остаются.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, cast

from sqlalchemy import or_, update
from sqlalchemy.engine import CursorResult

from hospitality.modules.requests.models import ServiceRequest
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_SNAPSHOTS = (
    (ServiceRequest.claimed_by_user_id, ServiceRequest.claimed_by_display_name),
    (ServiceRequest.closed_by_user_id, ServiceRequest.closed_by_display_name),
    (ServiceRequest.paid_by_user_id, ServiceRequest.paid_by_display_name),
    (ServiceRequest.directed_to_user_id, ServiceRequest.directed_to_display_name),
)


async def clear_erased_staff_names(user_ids: Collection[uuid.UUID]) -> int:
    """Обнулить снимки имён учёток `user_ids` в заявках текущего отеля; вернуть число правок.

    Под `tenant_context` вызывающего; идемпотентна — трогает только непустые снимки."""
    not_held = or_(
        ServiceRequest.staff_names_hold_until.is_(None),
        ServiceRequest.staff_names_hold_until <= utc_now(),
    )
    cleared = 0
    async with session_scope() as session:
        for user_column, name_column in _SNAPSHOTS:
            result = await session.execute(
                update(ServiceRequest)
                .where(user_column.in_(user_ids), name_column.is_not(None), not_held)
                .values({name_column: None})
            )
            cleared += cast("CursorResult[Any]", result).rowcount or 0
    if cleared:
        logger.info("service_request_staff_names_cleared", cleared=cleared)
    return cleared
