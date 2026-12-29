"""Назначение «Урока дня» (spec 0114 §3): каким главам учить и какие службы.

То же, что назначенный экзамен (`assignments.py`): главы — снимок «номер + название», «Снять» —
`archived_at`. Отличия: глава — хотя бы одна («весь кодекс» нельзя) и только утверждённая.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import select

from hospitality.modules.mentor.assignments import ERR_MENTOR_EXAM_UNAVAILABLE
from hospitality.modules.mentor.exams import require_codex
from hospitality.modules.mentor.lesson_models import MentorLessonAssignment
from hospitality.modules.mentor.lesson_schemas import LessonAssignmentRead
from hospitality.modules.mentor.models import MentorCodexArticle
from hospitality.modules.mentor.service import approval_in
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def create_lesson_assignment(
    *,
    chapter_numbers: Collection[int],
    service_keys: Collection[str],
    created_by_user_id: uuid.UUID | None,
) -> LessonAssignmentRead:
    """Назначить урок: `service_keys` пусто — всем.

    Глав, которых в кодексе нет или которые не утверждены (страница открыта до новой
    редакции), не берёт; не осталось ни одной — ERR-MENTOR-006. Кодекса нет — ERR-MENTOR-002.
    Ключи служб кабинет сверил с категориями отеля до вызова (ERR-AUTH-015).
    """
    await require_codex()
    async with session_scope() as session:
        approval = await approval_in(session)
        rows = await session.execute(
            select(MentorCodexArticle.chapter_number, MentorCodexArticle.chapter_title)
            .where(MentorCodexArticle.chapter_number.in_(chapter_numbers))
            .distinct()
            .order_by(MentorCodexArticle.chapter_number)
        )
        chapters: list[dict[str, int | str]] = [
            {"number": number, "title": title}
            for number, title in rows
            if approval.approves(number)
        ]
        if not chapters:
            raise AppError(
                code=ERR_MENTOR_EXAM_UNAVAILABLE,
                message="None of the chapters is approved in the current codex",
                status_code=409,
            )
        assignment = MentorLessonAssignment(
            chapters=chapters,
            service_keys=sorted(set(service_keys)),
            created_by_user_id=created_by_user_id,
            created_at=utc_now(),
        )
        session.add(assignment)
        await session.flush()
        result = LessonAssignmentRead.model_validate(assignment)
    logger.info(
        "mentor_lesson_assigned",
        chapter_count=len(result.chapters),
        service_count=len(result.service_keys),
    )
    return result


async def archive_lesson_assignment(assignment_id: uuid.UUID) -> bool:
    """«Снять»: `False` — назначения нет или оно уже снято (повтор ничего не меняет).

    Расписание сотрудников остаётся: назначат главу снова — повторения продолжатся (§4).
    """
    async with session_scope() as session:
        assignment = await session.get(MentorLessonAssignment, assignment_id, with_for_update=True)
        if assignment is None or assignment.archived_at is not None:
            return False
        assignment.archived_at = utc_now()
    logger.info("mentor_lesson_assignment_archived")
    return True


async def list_lesson_assignments() -> list[LessonAssignmentRead]:
    """Действующие назначения отеля, свежие сверху."""
    async with session_scope() as session:
        rows = await session.scalars(
            select(MentorLessonAssignment)
            .where(MentorLessonAssignment.archived_at.is_(None))
            .order_by(MentorLessonAssignment.created_at.desc())
        )
        return [LessonAssignmentRead.model_validate(row) for row in rows]
