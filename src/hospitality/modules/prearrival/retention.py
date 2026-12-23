"""Срок хранения приглашений к заезду (spec 0101 §7, spec 0032).

Приглашение, его ссылки и `email_hmac` живут срок данных о проживании: от выезда, а без
проживания — от даты заезда. Зовёт проход ретеншна канального ядра
(`channels/common/retention_steps.py`) внутри `tenant_context` каждого отеля, следом за
данными о проживании. Ссылки уходят каскадом. Приглашение с привязанным Stay ждёт, пока
ретеншн `guests` не удалит сам Stay — срок от выезда держит он. Отказы от писем
(`arrival_optouts`) здесь не удаляются: они бессрочны, пока отель пользуется письмами.
Идемпотентна (P-8).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival.models import ArrivalInvite
from hospitality.shared.db import session_scope

# Потолок приглашений за прогон: остаток подберёт следующий через час.
_BATCH: Final = 1000


async def delete_expired_invites(cutoff: datetime) -> int:
    """Удалить приглашения с датой заезда раньше `cutoff`, чьё проживание уже удалено."""
    async with session_scope() as session:
        candidates = [
            (invite_id, stay_id)
            for invite_id, stay_id in await session.execute(
                select(ArrivalInvite.id, ArrivalInvite.attached_stay_id)
                .where(ArrivalInvite.arrival_date < cutoff.date())
                .order_by(ArrivalInvite.arrival_date)
                .limit(_BATCH)
            )
        ]
    if not candidates:
        return 0
    alive = await guests_api.existing_stay_ids(
        {stay_id for _, stay_id in candidates if stay_id is not None}
    )
    doomed = [invite_id for invite_id, stay_id in candidates if stay_id not in alive]
    if not doomed:
        return 0
    async with session_scope() as session:
        result = await session.execute(delete(ArrivalInvite).where(ArrivalInvite.id.in_(doomed)))
    return cast("CursorResult[Any]", result).rowcount or 0
