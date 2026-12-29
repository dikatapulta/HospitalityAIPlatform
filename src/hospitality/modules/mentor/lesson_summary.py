"""Сводка «Урока дня» менеджеру (spec 0114 §9): общая картина за неделю, без имён и рейтингов.

Кого считать, решает кабинет (`learners`: действующие сотрудники с отметкой согласия и их
службы). Урок у сотрудника один на все назначения, поэтому назначению зачитывается тот, где была
хоть одна его статья: иначе назначенное сегодня показало бы чужие пройденные уроки. Статьи
прошлых дней сверяются по отпечатку — номер мог достаться другой.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import date, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.lesson_models import LessonStep, MentorLessonDay, MentorLessonItem
from hospitality.modules.mentor.lesson_schedule import article_digest
from hospitality.modules.mentor.lesson_schemas import (
    LessonAssignmentRead,
    LessonEntry,
    LessonNumbers,
    LessonSummary,
    ReturningArticle,
)
from hospitality.modules.mentor.lessons import taught_articles
from hospitality.modules.mentor.models import MentorCodexArticle, QuizGrade
from hospitality.modules.mentor.service import approval_in
from hospitality.shared.db import session_scope

LESSON_SUMMARY_DAYS: Final = 7
# Меньше сотрудников — и «прошли 0 из 1» уже говорит о человеке, а не о службе.
LESSON_SUMMARY_MIN_PEOPLE: Final = 3
# «Чаще всего возвращаются»: ошиблись не меньше стольких разных сотрудников, статей — не больше.
RETURNING_MIN_PEOPLE: Final = 3
RETURNING_SHOWN: Final = 5

_LEARNED: Final = (LessonStep.CONTROL, LessonStep.RETIRED)
_MISTAKES: Final = (QuizGrade.PARTIAL, QuizGrade.WRONG)

# Уроки сотрудников за окно сводки: чей и что в нём.
Days = Sequence[tuple[uuid.UUID, list[LessonEntry]]]


async def lesson_summaries(
    assignments: Sequence[LessonAssignmentRead],
    *,
    learners: Mapping[uuid.UUID, Collection[str]],
    today: date,
) -> dict[uuid.UUID, LessonSummary]:
    """Сводка каждого назначения за `LESSON_SUMMARY_DAYS` дней по `today` включительно."""
    if not assignments:
        return {}
    summaries: dict[uuid.UUID, LessonSummary] = {}
    async with session_scope() as session:
        approval = await approval_in(session)
        days = await _days(session, learners, today)
        learned = await _learned(session, learners)
        for assignment in assignments:
            chapters = {(chapter.number, chapter.title) for chapter in assignment.chapters}
            taught = await taught_articles(session, chapters, approval)
            articles = await _by_digest(session, taught)
            members = {user for user, keys in learners.items() if assignment.is_for(keys)}
            numbers: LessonNumbers | None = None
            if len(members) >= LESSON_SUMMARY_MIN_PEOPLE:
                mine = [(user, entries) for user, entries in days if user in members]
                known = sum(1 for user, number in learned if user in members and number in taught)
                numbers = LessonNumbers(
                    passed=_passed(mine, articles),
                    learned_average=known // len(members),
                    returning=_returning(mine, articles),
                )
            summaries[assignment.id] = LessonSummary(
                members=len(members), articles=len(taught), numbers=numbers
            )
    return summaries


async def _days(session: AsyncSession, users: Collection[uuid.UUID], today: date) -> Days:
    rows = await session.scalars(
        select(MentorLessonDay).where(
            MentorLessonDay.user_id.in_(users),
            MentorLessonDay.lesson_on > today - timedelta(days=LESSON_SUMMARY_DAYS),
        )
    )
    return [(row.user_id, [LessonEntry.model_validate(e) for e in row.articles]) for row in rows]


async def _learned(
    session: AsyncSession, users: Collection[uuid.UUID]
) -> list[tuple[uuid.UUID, str]]:
    """Выученные статьи: `(сотрудник, номер статьи)`."""
    rows = await session.execute(
        select(MentorLessonItem.user_id, MentorLessonItem.article_number).where(
            MentorLessonItem.user_id.in_(users), MentorLessonItem.step.in_(_LEARNED)
        )
    )
    return [(user, number) for user, number in rows]


async def _by_digest(
    session: AsyncSession, numbers: Collection[str]
) -> dict[str, ReturningArticle]:
    """Статьи нынешнего кодекса по отпечатку, в порядке кодекса."""
    rows = await session.scalars(
        select(MentorCodexArticle)
        .where(MentorCodexArticle.number.in_(numbers))
        .order_by(MentorCodexArticle.position)
    )
    return {
        article_digest(row.title, row.body, row.source): ReturningArticle(
            number=row.number, title=row.title
        )
        for row in rows
    }


def _passed(days: Days, articles: Mapping[str, ReturningArticle]) -> int:
    """Сколько разных сотрудников прошли хоть один урок со статьёй назначения."""
    return len(
        {
            user
            for user, entries in days
            if all(entry.answered for entry in entries)
            and any(entry.digest in articles for entry in entries)
        }
    )


def _returning(days: Days, articles: Mapping[str, ReturningArticle]) -> list[ReturningArticle]:
    """Статьи с наибольшим числом ошибок; меньше трёх ошибившихся — статья выдала бы человека."""
    mistakes: Counter[str] = Counter()
    people: dict[str, set[uuid.UUID]] = {}
    for user, entries in days:
        for entry in entries:
            if entry.digest in articles and entry.grade in _MISTAKES:
                mistakes[entry.digest] += 1
                people.setdefault(entry.digest, set()).add(user)
    order = list(articles)  # при равном числе ошибок — порядок кодекса
    shown = sorted(
        (digest for digest in mistakes if len(people[digest]) >= RETURNING_MIN_PEOPLE),
        key=lambda digest: (-mistakes[digest], order.index(digest)),
    )
    return [articles[digest] for digest in shown[:RETURNING_SHOWN]]
