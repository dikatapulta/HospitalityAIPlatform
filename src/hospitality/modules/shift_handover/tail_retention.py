"""Стирание текста хвостов: по сроку текстов гостя и по обращению гостя (spec 0103 §8).

«Только вставка» защищает суммы и факты, а не текст о госте: суть хвоста и тексты его
истории (примечания, «было → стало» сути) стираются, строки и суммы остаются; триггер
миграции 0146 пропускает у истории ровно это обнуление.

Срок — срок текстов гостя ([spec 0032](../../../../docs/specs/0032-guest-text-retention.md),
`messages_retention_days`), шаг `shift_tail_texts` прохода ретеншна: от закрытия хвоста; у
открытого — от выезда гостя (`guest_left_at`), а без связи с проживанием — от записи хвоста,
иначе забытый открытым хвост хранил бы текст бессрочно. Тем же сроком от выезда гостя Stay
удаляет ретеншн guests — ссылка `stay_id` у таких хвостов обнуляется здесь же.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.shift_handover.tail_models import ShiftTail, ShiftTailEvent
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def erase_texts(session: AsyncSession, tail_ids: Sequence[uuid.UUID]) -> None:
    """Суть хвостов и тексты их истории — NULL; время стирания — у хвоста."""
    await session.execute(
        update(ShiftTailEvent)
        .where(ShiftTailEvent.tail_id.in_(tail_ids), ShiftTailEvent.text_ciphertext.is_not(None))
        .values(text_ciphertext=None)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(ShiftTail)
        .where(ShiftTail.id.in_(tail_ids))
        .values(text_ciphertext=None, text_erased_at=utc_now())
        .execution_options(synchronize_session=False)
    )


async def clear_expired_tail_texts(cutoff: datetime) -> int:
    """Шаг ретеншна одного отеля (в его `tenant_context`): стереть текст хвостов, чей срок
    вышел; вернуть число хвостов. Повтор не находит строк (P-8)."""
    has_text = or_(
        ShiftTail.text_ciphertext.is_not(None),
        exists().where(
            ShiftTailEvent.tail_id == ShiftTail.id, ShiftTailEvent.text_ciphertext.is_not(None)
        ),
    )
    due = or_(
        ShiftTail.closed_at < cutoff,
        and_(ShiftTail.outcome.is_(None), ShiftTail.guest_left_at < cutoff),
        and_(
            ShiftTail.outcome.is_(None),
            ShiftTail.guest_left_at.is_(None),
            ShiftTail.stay_id.is_(None),
            ShiftTail.created_at < cutoff,
        ),
    )
    async with session_scope() as session:
        tail_ids = list(await session.scalars(select(ShiftTail.id).where(due, has_text)))
        if tail_ids:
            await erase_texts(session, tail_ids)
        await session.execute(
            update(ShiftTail)
            .where(ShiftTail.stay_id.is_not(None), ShiftTail.guest_left_at < cutoff)
            .values(stay_id=None)
            .execution_options(synchronize_session=False)
        )
    if tail_ids:
        logger.info("shift_tail.texts_expired", tails=len(tail_ids))
    return len(tail_ids)
