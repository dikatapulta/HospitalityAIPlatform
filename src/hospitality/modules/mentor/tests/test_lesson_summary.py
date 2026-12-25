"""Сводка «Урока дня» (spec 0114 §9): общие числа за неделю, пороги против узнавания человека."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from datetime import date, timedelta

from hospitality.modules.mentor.api import (
    LessonNumbers,
    LessonSummary,
    QuizGrade,
    create_lesson_assignment,
    lesson_summaries,
    list_lesson_assignments,
)
from hospitality.modules.mentor.tests.conftest import (
    LESSON_CHAPTERS,
    answer_lesson,
    lesson_codex,
    make_user,
)
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context

DAY = date(2026, 12, 25)
CORRECT, PARTIAL, WRONG = QuizGrade.CORRECT, QuizGrade.PARTIAL, QuizGrade.WRONG
CONCIERGE, PORTER = 2, 3  # главы LESSON_CHAPTERS: статьи 2–3 и 4–5


async def _staff(count: int) -> list[uuid.UUID]:
    return [await make_user(f"Сотрудник {n}") for n in range(count)]


async def _assign(chapter: int, *services: str) -> uuid.UUID:
    created = await create_lesson_assignment(
        chapter_numbers=[chapter], service_keys=services, created_by_user_id=None
    )
    return created.id


async def _pass(user: uuid.UUID, day: date, grades: Mapping[str, QuizGrade]) -> None:
    for number, grade in grades.items():
        await answer_lesson(user, number, grade, day)


async def _summary(
    assignment: uuid.UUID, learners: Mapping[uuid.UUID, Collection[str]], day: date = DAY
) -> LessonSummary:
    found = await lesson_summaries(await list_lesson_assignments(), learners=learners, today=day)
    return found[assignment]


async def _hotel_config(tenant_id: uuid.UUID) -> None:
    """Сверке расписания с новой редакцией нужен пояс отеля."""
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
            ),
        )


def _numbers(summary: LessonSummary) -> LessonNumbers:
    assert summary.numbers is not None
    return summary.numbers


async def test_numbers_of_a_week(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Прошёл — хоть один урок закончен за 7 дней; выучено — дошло до проверки или ушло."""
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        porter = await _assign(PORTER)
        first, second, third, fourth = await _staff(4)
        everyone: dict[uuid.UUID, list[str]] = {user: [] for user in (first, second, third, fourth)}
        for day in (DAY - timedelta(days=1), DAY):  # две верных подряд — обе статьи выучены
            await _pass(first, day, {"4": CORRECT, "5": CORRECT})
        for day in (DAY - timedelta(days=1), DAY):
            await _pass(second, day, {"4": CORRECT, "5": CORRECT})
        await _pass(third, DAY - timedelta(days=7), {"4": CORRECT, "5": CORRECT})  # окно ушло
        await answer_lesson(fourth, "4", CORRECT, DAY)  # урок не закончен
        summary = await _summary(porter, everyone)
        assert (summary.members, summary.articles) == (4, 2)
        assert _numbers(summary) == LessonNumbers(passed=2, learned_average=1, returning=[])
        assert _numbers(await _summary(porter, everyone, DAY - timedelta(days=1))).passed == 3


async def test_small_service_has_no_numbers(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Двое — «прошли 1 из 2» сказало бы о человеке: чисел нет; без согласия — не в счёт."""
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        porter = await _assign(PORTER, "reception")
        first, second, other = await _staff(3)
        await answer_lesson(first, "4", WRONG, DAY, services=["reception"])
        learners = {first: ["reception"], second: ["reception"], other: ["housekeeping"]}
        assert await _summary(porter, learners) == LessonSummary(
            members=2, articles=2, numbers=None
        )
        learners[other] = ["reception", "housekeeping"]
        assert _numbers(await _summary(porter, learners)).passed == 0


async def test_returning_articles_need_three_people(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Три ошибки двух человек статью не называют; трёх разных — называют, чаще — выше."""
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        porter = await _assign(PORTER)
        first, second, third = await _staff(3)
        everyone: dict[uuid.UUID, list[str]] = {user: [] for user in (first, second, third)}
        early = DAY - timedelta(days=2)
        await _pass(first, early, {"4": WRONG, "5": PARTIAL})
        await _pass(second, early, {"4": PARTIAL, "5": WRONG})
        await _pass(first, DAY, {"4": WRONG, "5": WRONG})
        assert _numbers(await _summary(porter, everyone)).returning == []
        await _pass(third, DAY, {"4": CORRECT, "5": WRONG})
        assert [a.number for a in _numbers(await _summary(porter, everyone)).returning] == ["5"]
        await _pass(second, DAY, {"4": CORRECT, "5": CORRECT})
        later = DAY + timedelta(days=1)
        await answer_lesson(third, "4", WRONG, later)
        returning = _numbers(await _summary(porter, everyone, later)).returning
        assert [(a.number, a.title) for a in returning] == [
            ("4", "Встреча гостя"),
            ("5", "Жалоба гостя"),
        ]


async def test_assignment_counts_only_its_own_articles(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Назначенное сегодня не показывает уроки по чужим главам; прошлые дни — по отпечатку:
    после перенумерации ошибка остаётся у своей статьи."""
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        porter = await _assign(PORTER)
        staff = await _staff(3)
        everyone: dict[uuid.UUID, list[str]] = {user: [] for user in staff}
        for user in staff:
            await _pass(user, DAY, {"4": WRONG, "5": CORRECT})
        concierge = await _assign(CONCIERGE)
        assert _numbers(await _summary(concierge, everyone)) == LessonNumbers(
            passed=0, learned_average=0, returning=[]
        )
        visit, complaint = LESSON_CHAPTERS["Портье"]
        await _hotel_config(two_tenants[0])
        await lesson_codex({**LESSON_CHAPTERS, "Портье": [complaint, visit]})
        numbers = _numbers(await _summary(porter, everyone))
        assert numbers.passed == 3
        assert [(a.number, a.title) for a in numbers.returning] == [("5", "Встреча гостя")]


async def test_unapproved_assignment_teaches_nothing(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    with tenant_context(two_tenants[0]):
        await lesson_codex()
        porter = await _assign(PORTER)
        await lesson_codex(approved=["Консьерж"])
        assert (await _summary(porter, {})).articles == 0


async def test_other_hotel_is_not_counted(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, tenant_b = two_tenants
    staff = await _staff(3)
    everyone: dict[uuid.UUID, list[str]] = {user: [] for user in staff}
    with tenant_context(tenant_a):
        await lesson_codex()
        await _assign(PORTER)
        for user in staff:
            await _pass(user, DAY, {"4": WRONG, "5": WRONG})
    with tenant_context(tenant_b):
        await lesson_codex()
        here = await _assign(PORTER)
        assert _numbers(await _summary(here, everyone)) == LessonNumbers(
            passed=0, learned_average=0, returning=[]
        )
