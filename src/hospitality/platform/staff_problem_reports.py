"""«Сообщить о проблеме» — замечания сотрудников о сбоях кабинета (spec 0097).

Все обращения к таблице — в этом файле, канон соседа «Без ответа» «Помощника»
(`ai/staff_help/unanswered.py`): пишет строку форма кабинета (`staff_portal/problem.py`),
читает страница суперадмина, считает копия утренней сводки основателю
(`channels/telegram/usage_pulse.py`), удаляет шаг ретеншна (`channels/common/retention_steps`).

Строка — без имени и без `user_id`: кто написал, Сервис не помнит. Текст сотрудник пишет
своими словами и может назвать гостя или коллегу (строка в `docs/PII_REGISTRY.md`),
поэтому живёт 90 дней от записи и в лог не пишется. Всё — под `tenant_context` (P-4): RLS
режет строки по отелю.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import ForeignKey, String, Uuid, delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Предел текста — один на форму, колонку и обрезку записи (spec 0097 §2).
TEXT_MAX_CHARS: Final = 1000
# Страница — имя шаблона кабинета без `.html`; пусто — неизвестна.
PAGE_MAX_CHARS: Final = 60


class StaffProblemReport(Base):
    """Сообщение сотрудника о проблеме в кабинете (spec 0097 §2). Тенантная таблица по
    канону `TenantIsolationCanary` (P-4); RLS — миграция 0101."""

    __tablename__ = "staff_problem_reports"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    text: Mapped[str] = mapped_column(String(TEXT_MAX_CHARS))
    page: Mapped[str] = mapped_column(String(PAGE_MAX_CHARS))
    # Список, счёт копии и ретеншн читают по возрасту.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)


@dataclass(frozen=True)
class ProblemReportRow:
    """Строка списка суперадмина — текст, страница и время, без автора."""

    text: str
    page: str
    created_at: datetime


async def record_report(text: str, page: str) -> None:
    """Записать сообщение текущего отеля; текст и страница уже проверены формой."""
    async with session_scope() as session:
        session.add(StaffProblemReport(text=text[:TEXT_MAX_CHARS], page=page[:PAGE_MAX_CHARS]))
    logger.info("staff.problem_reported", page=page)


async def list_reports(*, created_after: datetime, limit: int) -> list[ProblemReportRow]:
    """Сообщения текущего отеля не старше `created_after`, новые сверху; чужие отсекает RLS."""
    async with session_scope() as session:
        rows = await session.execute(
            select(StaffProblemReport.text, StaffProblemReport.page, StaffProblemReport.created_at)
            .where(StaffProblemReport.created_at >= created_after)
            .order_by(StaffProblemReport.created_at.desc(), StaffProblemReport.id)
            .limit(limit)
        )
        return [ProblemReportRow(text=t, page=p, created_at=at) for t, p, at in rows.all()]


async def count_reports(*, created_after: datetime, created_before: datetime) -> int:
    """Сообщения текущего отеля в полуоткрытом окне `[created_after, created_before)`.

    Границы — от вызывающего (канон `count_staff_logins`): сутки отеля считает тот, кто
    показывает число.
    """
    async with session_scope() as session:
        count = await session.scalar(
            select(func.count(StaffProblemReport.id)).where(
                StaffProblemReport.created_at >= created_after,
                StaffProblemReport.created_at < created_before,
            )
        )
    return int(count or 0)


async def delete_reports_before(cutoff: datetime) -> int:
    """Удалить сообщения текущего отеля старше `cutoff` — шаг ретеншна; вернуть число строк."""
    statement = delete(StaffProblemReport).where(StaffProblemReport.created_at < cutoff)
    async with session_scope() as session:
        return cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0
