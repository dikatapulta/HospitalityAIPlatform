"""«Без ответа» «Наставника» — вопрос «Спросить», на который в кодексе не нашлось статьи
(spec 0110 §3.3 п. 3, §4; issue #1613).

Канон — `ai/staff_help/unanswered.py` (spec 0094 §6): строка без имени и без `user_id`,
все обращения к таблице — в одном файле, окно и предел чтения задаёт страница. Пишет
строку ход «Спросить» (`ai/mentor/ask.py`), читает вкладка менеджера «Без ответа»
(`staff_portal/mentor_unanswered.py`), удаляет проход ретеншна модуля
(`dialogs.delete_expired_mentor_texts`) — тем же сроком, что реплики «Наставника».

Идемпотентность (P-8) своего ключа не требует: один вопрос — одна строка, повтор того же
вопроса — сигнал частоты, как у «Помощника». Текст вопроса в лог не пишется (PII_REGISTRY).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final, cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ForeignKey, String, Uuid, delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Предел строки — как у «Помощника» (spec 0094 §6): по списку дописывают кодекс, сути
# вопроса хватает начала, а хвост длинного вопроса (до 2000 знаков) — лишний текст сотрудника.
UNANSWERED_QUESTION_MAX_CHARS: Final = 500


class MentorUnanswered(Base):
    """Вопрос сотрудника «Наставнику», на который в кодексе не нашлось статьи.

    По этому списку руководитель отдела тренингов дописывает кодекс; читает его менеджер
    отеля. Строка — без имени и без `user_id`: кто спросил, Сервис не помнит. Вопрос
    сотрудник пишет своими словами и может назвать гостя или коллегу (строка в
    `docs/PII_REGISTRY.md`), поэтому строка живёт столько же, сколько реплики «Наставника»,
    и удаляется ретеншном по своему возрасту.
    """

    __tablename__ = "mentor_unanswered"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    question: Mapped[str] = mapped_column(String(UNANSWERED_QUESTION_MAX_CHARS))
    # Вкладка и ретеншн читают по возрасту — индекс по образцу `staff_help_unanswered`.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)


class UnansweredQuestionRead(BaseModel):
    """Строка вкладки «Без ответа» — только текст и дата."""

    model_config = ConfigDict(frozen=True)

    question: str
    created_at: datetime


async def record_unanswered(question: str) -> None:
    """Записать вопрос без статьи текущего отеля (внутри `tenant_context`, P-4)."""
    async with session_scope() as session:
        session.add(MentorUnanswered(question=question[:UNANSWERED_QUESTION_MAX_CHARS]))
    logger.info("mentor_unanswered_recorded")


async def list_unanswered(*, created_after: datetime, limit: int) -> list[UnansweredQuestionRead]:
    """Вопросы текущего отеля не старше `created_after`, новые сверху; чужие отсекает RLS."""
    async with session_scope() as session:
        rows = await session.execute(
            select(MentorUnanswered.question, MentorUnanswered.created_at)
            .where(MentorUnanswered.created_at >= created_after)
            .order_by(MentorUnanswered.created_at.desc(), MentorUnanswered.id)
            .limit(limit)
        )
        return [UnansweredQuestionRead(question=q, created_at=at) for q, at in rows.all()]


async def delete_unanswered_before(session: AsyncSession, cutoff: datetime) -> int:
    """Удалить вопросы текущего отеля старше `cutoff` в сессии прохода ретеншна; число строк."""
    statement = delete(MentorUnanswered).where(MentorUnanswered.created_at < cutoff)
    return cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0
