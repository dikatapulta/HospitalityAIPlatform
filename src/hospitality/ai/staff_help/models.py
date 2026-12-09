"""Таблица «Помощника» кабинета персонала (spec 0094 §6)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

# Предел вопроса — один на тело запроса (spec 0094 §3), колонку и обрезку записи.
QUESTION_MAX_CHARS: Final = 500


class StaffHelpUnanswered(Base):
    """Вопрос сотрудника, на который в справке не нашлось ответа (spec 0094 §6).

    По этому списку основатель дописывает справку; читает его только суперадмин. Строка —
    без имени и без `user_id`: кто спросил, Сервис не помнит. Текст вопроса сотрудник пишет
    своими словами и может назвать гостя или коллегу (строка в `docs/PII_REGISTRY.md`),
    поэтому строка живёт 90 дней от записи и удаляется ретеншном (канон spec 0032) — по
    своему возрасту, как `unanswered_questions` гостя.
    """

    __tablename__ = "staff_help_unanswered"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    question: Mapped[str] = mapped_column(String(QUESTION_MAX_CHARS))
    # Страница и ретеншн читают по возрасту — индекс по образцу `unanswered_questions`.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)
