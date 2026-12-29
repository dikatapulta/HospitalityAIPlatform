"""«Урок дня» в БД (spec 0114 §3–4 и §6): пул по назначениям, состав дня, вопрос и зачёт ответа."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import date, timedelta

import pytest
from sqlalchemy import select, update

from hospitality.modules.mentor.api import (
    ERR_MENTOR_NO_QUIZ_QUESTION,
    CodexArticleRead,
    ConversationMode,
    LessonRead,
    MessageRole,
    QuizGrade,
    delete_conversation,
    get_articles,
    get_conversation,
    open_lesson,
    open_lesson_question,
    quiz_stats_by_user,
    record_lesson_answer,
    start_lesson_question,
)
from hospitality.modules.mentor.lesson_models import (
    LessonStep,
    MentorLessonAssignment,
    MentorLessonDay,
    MentorLessonItem,
)
from hospitality.modules.mentor.models import MentorCodex
from hospitality.modules.mentor.tests.conftest import (
    LESSON_CHAPTERS,
    answer_lesson,
    ask_lesson,
    assign_lesson,
    lesson_codex,
    make_user,
    message,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

DAY = date(2026, 12, 25)


def _numbers(lesson: LessonRead) -> list[str]:
    return [article.number for article in lesson.articles]


async def _open(user: uuid.UUID, day: date = DAY, services: Sequence[str] = ()) -> LessonRead:
    return await open_lesson(user, service_keys=services, today=day)


async def _article(number: str) -> CodexArticleRead:
    return (await get_articles([number]))[number]


async def _record(
    user: uuid.UUID, article: CodexArticleRead, grade: QuizGrade | None, day: date = DAY
) -> LessonRead:
    answered = await record_lesson_answer(
        user, lesson_on=day, article=article, answer=message("Ответ"), grade=grade
    )
    return answered.lesson


async def _answer(
    user: uuid.UUID, number: str, grade: QuizGrade | None, day: date = DAY
) -> LessonRead:
    return await answer_lesson(user, number, grade, day)


async def _refused(user: uuid.UUID, article: CodexArticleRead, day: date = DAY) -> None:
    with pytest.raises(AppError) as error:
        await _record(user, article, QuizGrade.CORRECT, day)
    assert error.value.code == ERR_MENTOR_NO_QUIZ_QUESTION


async def _no_question(user: uuid.UUID) -> None:
    with pytest.raises(AppError) as error:
        await open_lesson_question(user)
    assert error.value.code == ERR_MENTOR_NO_QUIZ_QUESTION


async def _items(user: uuid.UUID) -> dict[str, tuple[LessonStep, int, date | None]]:
    async with session_scope() as session:
        rows = await session.scalars(
            select(MentorLessonItem).where(MentorLessonItem.user_id == user)
        )
        return {row.article_number: (row.step, row.correct_streak, row.due_on) for row in rows}


async def test_pool_is_assigned_chapters_of_the_employee(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Назначение «всем» или своей службе; чужой службе, снятое и глава, сменившая название,
    — не учат (§3)."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        assert not (await _open(user, services=["reception"])).assigned
        await assign_lesson(["Портье"], ["reception"])
        await assign_lesson([(1, "Прежнее название главы 1")])
        assert not (await _open(user, services=["housekeeping"])).assigned
        lesson = await _open(user, services=["reception", "concierge"])
        assert lesson.assigned and _numbers(lesson) == ["4", "5"]
        assert [article.rule_first for article in lesson.articles] == [True, True]
        async with session_scope() as session:
            await session.execute(update(MentorLessonAssignment).values(archived_at=utc_now()))
        assert not (await _open(await make_user("Другой"), services=["reception"])).assigned


async def test_unapproved_chapter_is_not_taught(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex(approved=["Портье"])
        await assign_lesson(["Консьерж", "Портье"])
        assert _numbers(await _open(user)) == ["4", "5"]


async def test_short_articles_only_when_there_are_no_long_ones(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, _ = two_tenants
    first, second = await make_user("Первый"), await make_user("Второй")
    short = {"Консьерж": [("Короткая", "Улыбнитесь.")], "Портье": LESSON_CHAPTERS["Портье"]}
    with tenant_context(tenant_a):
        await lesson_codex(short)
        await assign_lesson(["Консьерж"])
        assert _numbers(await _open(first)) == ["1"]
        await assign_lesson(["Портье"])
        assert _numbers(await _open(second)) == ["2", "3"]


async def test_composition_is_fixed_for_the_day(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Состав дня не меняется — ни назначением, ни ответом с ошибкой; пустой день не записан."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await _open(user)  # назначения нет — день не зафиксирован пустым
        await assign_lesson(["Портье"])
        assert _numbers(await _open(user)) == ["4", "5"]
        await assign_lesson(["Консьерж"])
        after = await _answer(user, "4", QuizGrade.WRONG)
        assert _numbers(after) == ["4", "5"] and after.current is not None
        assert after.current.number == "5" and not after.completed
        assert await _open(user) == after
        done = await _answer(user, "5", QuizGrade.CORRECT)
        assert done.completed and [a.grade for a in done.articles] == ["wrong", "correct"]
        assert await _items(user) == {
            "4": (LessonStep.LEARNING, 0, DAY + timedelta(days=2)),
            "5": (LessonStep.LEARNING, 1, DAY + timedelta(days=1)),
        }
        # Оценки урока — практика, а не проверка: в «Где ошибаются» их нет (§6).
        assert await quiz_stats_by_user(user_ids=[user]) == []


async def test_two_tabs_open_one_lesson(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        first, second = await asyncio.gather(_open(user), _open(user))
        assert first == second
        async with session_scope() as session:
            assert len((await session.scalars(select(MentorLessonDay))).all()) == 1


async def test_lesson_waits_for_the_codex_upload(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Загрузка держит строку кодекса: урок не соберётся по статьям, которые она меняет."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        async with session_scope() as session:
            await session.execute(update(MentorCodex).values(sha256="0" * 64))
            opening = asyncio.create_task(_open(user))
            done, _ = await asyncio.wait({opening}, timeout=0.3)
            assert not done
        assert _numbers(await opening) == ["4", "5"]


async def test_article_goes_all_the_way_to_retired(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Верно сегодня, завтра и через 28 дней — статья ушла; правило — только в первый раз."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex({"Портье": LESSON_CHAPTERS["Портье"][:1]})
        await assign_lesson(["Портье"])
        rules = []
        for day in (DAY, DAY + timedelta(days=1), DAY + timedelta(days=29)):
            lesson = await _open(user, day)
            rules.append([article.rule_first for article in lesson.articles])
            assert (await _answer(user, "1", QuizGrade.CORRECT, day)).completed
        assert rules == [[True], [False], [False]]
        assert await _items(user) == {"1": (LessonStep.RETIRED, 3, None)}
        empty = await _open(user, DAY + timedelta(days=60))
        assert empty.assigned and empty.articles == [] and not empty.completed


async def test_ungraded_answer_closes_the_day_and_returns_tomorrow(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Оценку модели не разобрать: урок пройден, шаг прежний, статья — первой завтра."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    tomorrow = DAY + timedelta(days=1)
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _open(user)
        await _answer(user, "4", QuizGrade.CORRECT)
        assert (await _answer(user, "5", None)).completed
        assert (await _items(user))["5"] == (LessonStep.NEW, 0, tomorrow)
        await _open(user, tomorrow)
        after = await _answer(user, "4", None, tomorrow)  # разобранной была только вчерашняя
        assert (await _items(user))["4"] == (LessonStep.LEARNING, 1, DAY + timedelta(days=2))
        assert [(a.number, a.rule_first) for a in after.articles if not a.answered] == [("5", True)]


async def test_article_out_of_the_pool_waits_and_keeps_its_step(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"], ["reception"])
        await _open(user, services=["reception"])
        await answer_lesson(user, "4", QuizGrade.CORRECT, DAY, services=["reception"])
        later = DAY + timedelta(days=3)
        moved = await _open(user, later, services=["housekeeping"])  # сменилась служба
        assert not moved.assigned and moved.articles == []
        back = await _open(user, later, services=["reception"])
        assert [(a.number, a.rule_first) for a in back.articles] == [("4", False), ("5", True)]
        assert (await _items(user))["4"] == (LessonStep.LEARNING, 1, DAY + timedelta(days=1))


async def test_answer_out_of_turn_is_refused(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """ERR-MENTOR-003: урок не открыт, вопроса нет, статья не из урока, ответ уже зачтён."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        article, foreign = await _article("4"), await _article("1")
        await _refused(user, article)
        await _open(user)
        await _refused(user, article)  # вопроса не задавали
        await _no_question(user)
        await ask_lesson(user, "4", DAY)
        await _refused(user, foreign)
        await _refused(user, await _article("5"))  # статья урока, но спросили о другой
        results = await asyncio.gather(
            *(_record(user, article, QuizGrade.CORRECT) for _ in range(2)), return_exceptions=True
        )
        assert sum(isinstance(result, AppError) for result in results) == 1
        assert await _items(user) == {"4": (LessonStep.LEARNING, 1, DAY + timedelta(days=1))}
        await _no_question(user)


async def test_question_and_answer_live_in_the_lesson_dialog(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Реплики — в диалоге `lesson`, «Тренировка» их не видит; «Начать заново» стирает диалог,
    а расписание и состав дня остаются (§6)."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await ask_lesson(user, "4", DAY)
        asked = await open_lesson_question(user)
        assert (asked.lesson_on, asked.article.number) == (DAY, "4")
        assert asked.question == "Вопрос по статье 4?"
        await _record(user, asked.article, QuizGrade.WRONG)
        dialog = await get_conversation(user, ConversationMode.LESSON)
        assert dialog is not None
        assert [m.text for m in dialog.messages] == ["Вопрос по статье 4?", "Ответ"]
        assert await get_conversation(user, ConversationMode.QUIZ) is None
        await ask_lesson(user, "5", DAY)
        before = await _open(user)
        assert await delete_conversation(user, ConversationMode.LESSON)
        await _no_question(user)
        assert await _open(user) == before and set(await _items(user)) == {"4"}


async def test_answer_after_midnight_counts_for_the_lesson_of_the_question(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Ночная смена: спросили в 23:59, ответили после полуночи — зачтён вчерашний урок; открыли
    уже сегодняшний с той же статьёй — ответ идёт ему."""
    tenant_a, _ = two_tenants
    user, second = await make_user("Айгерим"), await make_user("Второй")
    tomorrow = DAY + timedelta(days=1)
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await ask_lesson(user, "4", DAY)
        asked = await open_lesson_question(user)
        assert asked.lesson_on == DAY
        await _record(user, asked.article, QuizGrade.WRONG, asked.lesson_on)
        assert (await _items(user))["4"] == (LessonStep.LEARNING, 0, DAY + timedelta(days=2))
        await ask_lesson(second, "4", DAY)
        await _open(second, tomorrow)
        assert (await open_lesson_question(second)).lesson_on == tomorrow


async def test_question_is_not_opened_for_a_changed_lesson(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Пока модель писала вопрос, на статью ответили в другой вкладке — вопрос не открывается."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        entry = (await _open(user)).articles[0]
        await _answer(user, "4", QuizGrade.CORRECT)
        late = message("Поздний вопрос?", MessageRole.ASSISTANT)
        with pytest.raises(AppError) as error:
            await start_lesson_question(user, lesson_on=DAY, entry=entry, question=late)
        assert error.value.code == ERR_MENTOR_NO_QUIZ_QUESTION
        await _no_question(user)


async def test_lessons_are_isolated_between_employees_and_hotels(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Сотрудник двух отелей учится в каждом отдельно; коллега своего расписания не теряет."""
    tenant_a, tenant_b = two_tenants
    user, colleague = await make_user("Айгерим"), await make_user("Коллега")
    with tenant_context(tenant_a):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _open(user)
        await _answer(user, "4", QuizGrade.CORRECT)
        await _answer(user, "5", QuizGrade.WRONG)
        assert await _items(colleague) == {}
        fresh = await _open(colleague)
        assert _numbers(fresh) == ["4", "5"] and not any(a.answered for a in fresh.articles)
    with tenant_context(tenant_b):
        assert await _items(user) == {}
        await lesson_codex()
        assert not (await _open(user)).assigned  # назначение отеля A здесь не видно
        await assign_lesson(["Портье"])
        assert not any(article.answered for article in (await _open(user)).articles)
    with tenant_context(tenant_a):
        assert set(await _items(user)) == {"4", "5"}
        assert (await _open(user)).completed
