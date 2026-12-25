"""Назначение «Урока дня» менеджером (spec 0114 §3): только утверждённые главы, «Снять», RLS."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from hospitality.modules.mentor.api import (
    ERR_MENTOR_CODEX_MISSING,
    ERR_MENTOR_EXAM_UNAVAILABLE,
    archive_lesson_assignment,
    create_lesson_assignment,
    list_lesson_assignments,
    open_lesson,
)
from hospitality.modules.mentor.tests.conftest import lesson_codex, make_user
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

DAY = date(2026, 12, 25)


async def _assign(*chapters: int, services: tuple[str, ...] = ()) -> uuid.UUID:
    created = await create_lesson_assignment(
        chapter_numbers=chapters, service_keys=services, created_by_user_id=None
    )
    return created.id


async def test_assignment_takes_only_approved_chapters(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Снимок — номер и название; неутверждённую и пропавшую не берёт, ни одной — отказ."""
    with tenant_context(two_tenants[0]):
        with pytest.raises(AppError) as missing:
            await _assign(3)
        assert missing.value.code == ERR_MENTOR_CODEX_MISSING
        await lesson_codex(approved=["Портье"])
        for chapters in ((2,), (99,)):
            with pytest.raises(AppError) as refused:
                await _assign(*chapters)
            assert refused.value.code == ERR_MENTOR_EXAM_UNAVAILABLE
        await _assign(3, 2, 99, services=("reception",))
        [assignment] = await list_lesson_assignments()
        assert [(c.number, c.title) for c in assignment.chapters] == [(3, "Портье")]
        assert assignment.service_keys == ["reception"]


async def test_archived_assignment_is_not_taught(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    user = await make_user("Айгерим")
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        first, second = await _assign(2), await _assign(3)
        assert [a.id for a in await list_lesson_assignments()] == [second, first]
        assert await archive_lesson_assignment(first) is True
        assert await archive_lesson_assignment(first) is False
        assert [a.id for a in await list_lesson_assignments()] == [second]
        lesson = await open_lesson(user, service_keys=[], today=DAY)
        assert [article.number for article in lesson.articles] == ["4", "5"]


async def test_other_hotel_neither_sees_nor_archives(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        assignment = await _assign(3)
    with tenant_context(two_tenants[1]):
        assert await list_lesson_assignments() == []
        assert await archive_lesson_assignment(assignment) is False
    with tenant_context(two_tenants[0]):
        assert len(await list_lesson_assignments()) == 1
