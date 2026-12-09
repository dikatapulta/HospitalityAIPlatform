"""«Без ответа» «Помощника» — запись, чтение и удаление строк (spec 0094 §6).

Канон — сосед гостя `channels/common/unanswered_questions.py`: все обращения к таблице
лежат в одном файле, окно и предел чтения задаёт страница. Пишет строку `ask.py`, читает
страница суперадмина (`staff_portal/staff_help.py`), удаляет шаг ретеншна (`channels/common/retention_steps`).

Идемпотентность (P-8) своего ключа не требует: один вопрос — одна строка, повтор того же
вопроса — сигнал частоты, как у гостя. Текст вопроса в лог не пишется (PII_REGISTRY).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult

from hospitality.ai.staff_help.models import QUESTION_MAX_CHARS, StaffHelpUnanswered
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def record_unanswered(question: str) -> None:
    """Записать вопрос без ответа текущего отеля (внутри `tenant_context`, P-4)."""
    async with session_scope() as session:
        session.add(StaffHelpUnanswered(question=question[:QUESTION_MAX_CHARS]))
    logger.info("staff_help.unanswered_recorded")


@dataclass(frozen=True)
class UnansweredRow:
    """Строка страницы «Помощник: вопросы без ответа» — только текст и дата."""

    question: str
    created_at: datetime


async def list_unanswered(*, created_after: datetime, limit: int) -> list[UnansweredRow]:
    """Вопросы текущего отеля не старше `created_after`, новые сверху; чужие отсекает RLS."""
    async with session_scope() as session:
        rows = await session.execute(
            select(StaffHelpUnanswered.question, StaffHelpUnanswered.created_at)
            .where(StaffHelpUnanswered.created_at >= created_after)
            .order_by(StaffHelpUnanswered.created_at.desc(), StaffHelpUnanswered.id)
            .limit(limit)
        )
        return [UnansweredRow(question=q, created_at=at) for q, at in rows.all()]


async def delete_unanswered_before(cutoff: datetime) -> int:
    """Удалить вопросы текущего отеля старше `cutoff` — шаг ретеншна; вернуть число строк."""
    statement = delete(StaffHelpUnanswered).where(StaffHelpUnanswered.created_at < cutoff)
    async with session_scope() as session:
        return cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0
