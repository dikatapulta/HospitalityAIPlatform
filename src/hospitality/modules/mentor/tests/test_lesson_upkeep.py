"""«Урок дня»: новая редакция кодекса (spec 0114 §5) и срок хранения дней (§10).

Часы — полночь отеля уже позади, а в UTC ещё вчера: «сегодня» обязано быть датой отеля.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from hospitality.modules.mentor import lesson_upkeep
from hospitality.modules.mentor.api import (
    ERR_MENTOR_NO_QUIZ_QUESTION,
    QuizGrade,
    delete_expired_mentor_texts,
    get_articles,
    lesson_article,
    open_lesson,
    open_lesson_question,
    record_lesson_answer,
)
from hospitality.modules.mentor.lesson_models import (
    LessonStep,
    MentorLessonDay,
    MentorLessonItem,
)
from hospitality.modules.mentor.lesson_schedule import article_digest
from hospitality.modules.mentor.tests.conftest import (
    LESSON_CHAPTERS,
    LONG,
    Chapters,
    answer_lesson,
    ask_lesson,
    assign_lesson,
    lesson_codex,
    make_user,
    message,
)
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

NOW = datetime(2026, 12, 25, 20, 30, tzinfo=UTC)
TODAY = date(2026, 12, 26)
VISIT, COMPLAINT = LESSON_CHAPTERS["Портье"]


@pytest.fixture
async def hotels(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, uuid.UUID]:
    monkeypatch.setattr(lesson_upkeep, "utc_now", lambda: NOW)
    for tenant_id in two_tenants:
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
    return two_tenants


async def _learn(user: uuid.UUID, grades: dict[str, QuizGrade | None], day: date = TODAY) -> None:
    """Открыть урок дня и ответить на статьи `grades`."""
    await open_lesson(user, service_keys=[], today=day)
    for number, grade in grades.items():
        await answer_lesson(user, number, grade, day)


async def _schedule(user: uuid.UUID) -> dict[str, tuple[LessonStep, int, date | None]]:
    async with session_scope() as session:
        rows = (
            await session.scalars(select(MentorLessonItem).where(MentorLessonItem.user_id == user))
        ).all()
    current = await get_articles([row.article_number for row in rows])
    digests = {number: article_digest(a.title, a.body, a.source) for number, a in current.items()}
    assert {row.article_number: row.article_digest for row in rows} == digests
    return {row.article_number: (row.step, row.correct_streak, row.due_on) for row in rows}


async def _days(user: uuid.UUID) -> list[date]:
    async with session_scope() as session:
        return list(
            await session.scalars(
                select(MentorLessonDay.lesson_on)
                .where(MentorLessonDay.user_id == user)
                .order_by(MentorLessonDay.lesson_on)
            )
        )


def _porter(*articles: tuple[str, str]) -> Chapters:
    return {**LESSON_CHAPTERS, "Портье": list(articles)}


CORRECT_ONCE = (LessonStep.LEARNING, 1, TODAY + timedelta(days=1))
MISTAKE = (LessonStep.LEARNING, 0, TODAY + timedelta(days=2))


async def test_same_edition_changes_nothing(hotels: tuple[uuid.UUID, uuid.UUID]) -> None:
    user = await make_user("Айгерим")
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _learn(user, {"4": QuizGrade.CORRECT, "5": QuizGrade.WRONG})
        await lesson_codex()
        assert await _schedule(user) == {"4": CORRECT_ONCE, "5": MISTAKE}


async def test_renumbered_article_keeps_its_schedule(
    hotels: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Вставка впереди сдвинула номера; обменявшиеся номерами статьи загрузку не срывают."""
    first, second = await make_user("Первый"), await make_user("Второй")
    learned = {"4": QuizGrade.CORRECT, "5": QuizGrade.WRONG}
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _learn(first, dict(learned))
        await _learn(second, dict(learned))
        await lesson_codex(_porter(COMPLAINT, VISIT))
        for user in (first, second):
            assert await _schedule(user) == {"5": CORRECT_ONCE, "4": MISTAKE}
        await lesson_codex(_porter(("Вставка", f"Вставка. {LONG}"), VISIT, COMPLAINT))
        for user in (first, second):
            assert await _schedule(user) == {"5": CORRECT_ONCE, "6": MISTAKE}


async def test_rewritten_article_is_learned_again(
    hotels: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Тот же номер и название, текст другой: учится заново — и ушедшая из урока тоже."""
    user = await make_user("Айгерим")
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        for back in (29, 28, 0):  # статья 4 ушла: верно, назавтра верно, через 28 дней верно
            await _learn(user, {"4": QuizGrade.CORRECT}, TODAY - timedelta(days=back))
        assert (await _schedule(user))["4"][0] is LessonStep.RETIRED
        await lesson_codex(_porter((VISIT[0], f"Встреча по-новому. {LONG}"), COMPLAINT))
        assert (await _schedule(user))["4"] == (LessonStep.NEW, 0, TODAY)
        lesson = await open_lesson(user, service_keys=[], today=TODAY)
        assert [(a.number, a.rule_first) for a in lesson.articles] == [("4", True), ("5", True)]


async def test_vanished_and_ambiguous_articles_are_dropped(
    hotels: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """П. 4: статьи нет, на её месте другая, или одинаковых стало две — строка удаляется."""
    user = await make_user("Айгерим")
    other = ("Багаж", f"Багаж. {LONG}")
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _learn(user, {"4": QuizGrade.CORRECT, "5": QuizGrade.CORRECT})
        await lesson_codex(_porter(other, VISIT, VISIT))  # «Встреча» — под номерами 5 и 6
        assert await _schedule(user) == {}


async def test_upload_resets_only_the_unfinished_lesson_of_today(
    hotels: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Пройденный сегодня урок остаётся — второго урока и второго напоминания за день нет."""
    done, halfway = await make_user("Прошёл"), await make_user("На середине")
    yesterday = TODAY - timedelta(days=1)
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _learn(done, {"4": QuizGrade.CORRECT, "5": None})
        await _learn(halfway, {"4": QuizGrade.CORRECT}, yesterday)
        await _learn(halfway, {"4": QuizGrade.CORRECT})  # статья 5 осталась без ответа
        await lesson_codex(_porter(("Вставка", f"Вставка. {LONG}"), VISIT, COMPLAINT))
        assert await _days(done) == [TODAY]
        assert (await open_lesson(done, service_keys=[], today=TODAY)).completed
        assert await _days(halfway) == [yesterday]
        again = await open_lesson(halfway, service_keys=[], today=TODAY)
        # Вставка и прежняя 5 под новым номером; прежняя 4 сегодня уже отвечена.
        assert [a.number for a in again.articles] == ["4", "6"]


async def test_other_hotel_is_not_touched(hotels: tuple[uuid.UUID, uuid.UUID]) -> None:
    user = await make_user("Сотрудник двух отелей")
    for tenant_id in hotels:
        with tenant_context(tenant_id):
            await lesson_codex()
            await assign_lesson(["Портье"])
            await _learn(user, {"4": QuizGrade.CORRECT})
    with tenant_context(hotels[0]):
        await lesson_codex({"Портье": [COMPLAINT]})
        assert await _schedule(user) == {} and await _days(user) == []
    with tenant_context(hotels[1]):
        assert await _schedule(user) == {"4": CORRECT_ONCE} and await _days(user) == [TODAY]


async def test_lesson_days_live_thirty_days(hotels: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Состав дня уходит через 30 дней, расписание живёт с учёткой; повтор ничего не находит."""
    user = await make_user("Айгерим")
    kept = NOW.date() - timedelta(days=30)
    texts_before = NOW - timedelta(days=90)
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _learn(user, {"4": QuizGrade.CORRECT, "5": None}, kept - timedelta(days=1))
        await _learn(user, {"4": QuizGrade.CORRECT}, kept)
        first = await delete_expired_mentor_texts(created_before=texts_before)
        second = await delete_expired_mentor_texts(created_before=texts_before)
        assert (first.lesson_days_deleted, second.lesson_days_deleted) == (1, 0)
        assert await _days(user) == [kept]
        assert set(await _schedule(user)) == {"4", "5"}


async def test_question_about_the_previous_text_is_closed(
    hotels: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Новая редакция снимает открытый вопрос. Ответ, проверку которого модель писала в этот
    миг, вчерашнему уроку не зачтётся, даже если о той же статье уже спросили заново."""
    user = await make_user("Айгерим")
    yesterday = TODAY - timedelta(days=1)
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await ask_lesson(user, "4", yesterday)
        asked = await open_lesson_question(user)
        assert (asked.lesson_on, asked.article.title) == (yesterday, VISIT[0])

        await lesson_codex(_porter((VISIT[0], f"По-новому. {LONG}"), COMPLAINT))
        # Сегодняшний урок спросит ту же статью по-новому: прежний вопрос ему не достаётся.
        lesson = await open_lesson(user, service_keys=[], today=TODAY)
        assert lesson.current is not None and lesson.current.number == "4"
        with pytest.raises(AppError) as closed:
            await open_lesson_question(user)
        assert closed.value.code == ERR_MENTOR_NO_QUIZ_QUESTION

        await ask_lesson(user, "4", TODAY)
        with pytest.raises(AppError) as late:
            await record_lesson_answer(
                user,
                lesson_on=yesterday,
                article=asked.article,
                answer=message("Ответ"),
                grade=QuizGrade.CORRECT,
            )
        assert late.value.code == ERR_MENTOR_NO_QUIZ_QUESTION
        assert await _schedule(user) == {}


async def test_finished_lesson_does_not_name_a_foreign_article(
    hotels: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Пройденный урок держит номера прежней редакции: статья находится, пока под номером тот
    же текст, — чужое название по номеру не подставляется (§5)."""
    user = await make_user("Айгерим")
    with tenant_context(hotels[0]):
        await lesson_codex()
        await assign_lesson(["Портье"])
        await _learn(user, {"4": QuizGrade.CORRECT, "5": QuizGrade.WRONG})
        await lesson_codex(_porter(COMPLAINT, VISIT))
        lesson = await open_lesson(user, service_keys=[], today=TODAY)
        assert lesson.completed and [a.number for a in lesson.articles] == ["4", "5"]
        assert [await lesson_article(entry) for entry in lesson.articles] == [None, None]
