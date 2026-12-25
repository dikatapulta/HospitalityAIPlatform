"""«Урок дня» сотрудника (spec 0114 §3–4): пул статей, состав дня и зачёт ответа.

Состав собирается при первом открытии дня и до конца дня не меняется; сбрасывает его только
новая редакция кодекса (`lesson_upkeep.sync_lessons`). Сборка состава и зачёт берут строку
кодекса `FOR SHARE`: загрузка держит её до конца, и урок не соберётся и не зачтётся по статьям,
которые она в этот миг меняет. День и службы сотрудника передаёт вызывающий: пояс отеля и учётки
модуль не знает.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.dialogs import ERR_MENTOR_NO_QUIZ_QUESTION
from hospitality.modules.mentor.lesson_models import (
    LessonStep,
    MentorLessonAssignment,
    MentorLessonDay,
    MentorLessonItem,
)
from hospitality.modules.mentor.lesson_schedule import (
    Progress,
    after_answer,
    article_digest,
    compose_lesson,
)
from hospitality.modules.mentor.models import MentorCodex, MentorCodexArticle, QuizGrade
from hospitality.modules.mentor.schemas import (
    CodexArticleRead,
    LessonArticleRead,
    LessonEntry,
    LessonRead,
)
from hospitality.modules.mentor.service import QUIZ_MIN_ARTICLE_CHARS, approval_in
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def open_lesson(
    user_id: uuid.UUID, *, service_keys: Collection[str], today: date
) -> LessonRead:
    """Урок сотрудника на `today` (местная дата отеля); первое открытие дня фиксирует состав.

    `service_keys` — нынешние службы сотрудника (spec 0045). Показать нечего — урок пуст и
    не записывается: главу, назначенную среди дня, следующее открытие уже увидит.
    """
    async with session_scope() as session:
        day = await _day(session, user_id, today)
        if day is None:
            await _hold_codex(session)
            pool = await _pool(session, service_keys)
            if not pool:
                return LessonRead(lesson_on=today, assigned=False, articles=[])
            chosen = compose_lesson(pool, await _progress(session, user_id, pool), on=today)
            if not chosen:
                return LessonRead(lesson_on=today, assigned=True, articles=[])
            await _store_day(session, user_id, today, chosen)
            day = await _day(session, user_id, today)
            if day is None:  # pragma: no cover — строку только что вставили или она была
                raise RuntimeError("mentor lesson day vanished after insert")
            logger.info("mentor_lesson_composed", articles=len(day.articles))
        return await _read(session, day)


async def record_lesson_answer(
    user_id: uuid.UUID, *, lesson_on: date, article: CodexArticleRead, grade: QuizGrade | None
) -> LessonRead:
    """Зачесть ответ урока дня `lesson_on` и назначить статье следующий показ (§4).

    `article` — статья, по которой проверяли ответ. Её в уроке нет, ответ уже зачтён или
    кодекс за время проверки сменил её текст — ERR-MENTOR-003: оценка была бы не о том.
    `grade=None` — оценку модели не разобрать: день статья закрывает, а придёт она завтра.
    """
    digest = article_digest(article.title, article.body, article.source)
    async with session_scope() as session:
        await _hold_codex(session)
        day = await _day(session, user_id, lesson_on, lock=True)
        entries = [] if day is None else [LessonEntry.model_validate(row) for row in day.articles]
        answered = LessonEntry(number=article.number, digest=digest, answered=True, grade=grade)
        asked = answered.model_copy(update={"answered": False, "grade": None})
        current = await _digests(session, [article.number])
        if day is None or asked not in entries or current.get(article.number) != digest:
            raise AppError(
                code=ERR_MENTOR_NO_QUIZ_QUESTION,
                message="The article is not waiting for an answer in this lesson",
                status_code=409,
            )
        entries[entries.index(asked)] = answered
        day.articles = [entry.model_dump(mode="json") for entry in entries]
        item = await session.scalar(
            select(MentorLessonItem)
            .where(
                MentorLessonItem.user_id == user_id,
                MentorLessonItem.article_number == article.number,
            )
            .with_for_update()
        )
        if item is None:
            item = MentorLessonItem(
                user_id=user_id,
                article_number=article.number,
                article_digest=digest,
                step=LessonStep.NEW,
                correct_streak=0,
                due_on=lesson_on,
            )
            session.add(item)
        item.step, item.correct_streak, item.due_on = after_answer(
            _progress_of(item), grade, on=lesson_on
        )
        item.last_grade = grade or item.last_grade
        item.last_shown_on = lesson_on
        await session.flush()
        result = await _read(session, day)
        step = item.step
    logger.info(
        "mentor_lesson_answered",
        article_number=article.number,
        grade=grade and grade.value,
        step=step.value,
        completed=result.completed,
    )
    return result


async def _hold_codex(session: AsyncSession) -> None:
    await session.execute(select(MentorCodex.id).with_for_update(read=True))


async def _day(
    session: AsyncSession, user_id: uuid.UUID, lesson_on: date, *, lock: bool = False
) -> MentorLessonDay | None:
    query = select(MentorLessonDay).where(
        MentorLessonDay.user_id == user_id, MentorLessonDay.lesson_on == lesson_on
    )
    found: MentorLessonDay | None = await session.scalar(query.with_for_update() if lock else query)
    return found


async def _pool(session: AsyncSession, service_keys: Collection[str]) -> list[str]:
    """Номера статей, которым учат сотрудника, по порядку кодекса (§3).

    Главы действующих назначений «всем» и его служб, найденные в нынешнем кодексе по номеру
    и названию и утверждённые в нём. Короткие статьи — только если длинных нет, как в
    «Тренировке» (`pick_quiz_article`).
    """
    assignments = await session.scalars(
        select(MentorLessonAssignment).where(MentorLessonAssignment.archived_at.is_(None))
    )
    assigned = {
        (chapter["number"], chapter["title"])
        for assignment in assignments
        if not assignment.service_keys or not set(service_keys).isdisjoint(assignment.service_keys)
        for chapter in assignment.chapters
    }
    if not assigned:
        return []
    approval = await approval_in(session)
    rows = await session.execute(
        select(
            MentorCodexArticle.number,
            MentorCodexArticle.chapter_number,
            MentorCodexArticle.chapter_title,
            func.length(MentorCodexArticle.body),
        ).order_by(MentorCodexArticle.position)
    )
    articles = [
        (number, length)
        for number, chapter, title, length in rows
        if (chapter, title) in assigned and approval.approves(chapter)
    ]
    long = [number for number, length in articles if length >= QUIZ_MIN_ARTICLE_CHARS]
    return long or [number for number, _ in articles]


async def _progress(
    session: AsyncSession, user_id: uuid.UUID, numbers: Collection[str]
) -> dict[str, Progress]:
    """Повторения сотрудника по номерам статей; не встречавшихся ему в словаре нет."""
    rows = await session.scalars(
        select(MentorLessonItem).where(
            MentorLessonItem.user_id == user_id, MentorLessonItem.article_number.in_(numbers)
        )
    )
    return {row.article_number: _progress_of(row) for row in rows}


def _progress_of(item: MentorLessonItem) -> Progress:
    return Progress(item.step, item.correct_streak, item.due_on)


async def _digests(session: AsyncSession, numbers: Collection[str]) -> dict[str, str]:
    rows = await session.execute(
        select(
            MentorCodexArticle.number,
            MentorCodexArticle.title,
            MentorCodexArticle.body,
            MentorCodexArticle.source,
        ).where(MentorCodexArticle.number.in_(numbers))
    )
    return {number: article_digest(title, body, source) for number, title, body, source in rows}


async def _store_day(
    session: AsyncSession, user_id: uuid.UUID, lesson_on: date, numbers: Sequence[str]
) -> None:
    """Записать состав дня; открытый в двух вкладках разом — остаётся первый."""
    digests = await _digests(session, numbers)
    await session.execute(
        insert(MentorLessonDay)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            lesson_on=lesson_on,
            articles=[
                LessonEntry(number=number, digest=digests[number]).model_dump(mode="json")
                for number in numbers
            ],
        )
        .on_conflict_do_nothing(constraint="uq_mentor_lesson_days_tenant_id_user_id_lesson_on")
    )


async def _read(session: AsyncSession, day: MentorLessonDay) -> LessonRead:
    entries = [LessonEntry.model_validate(row) for row in day.articles]
    progress = await _progress(session, day.user_id, [entry.number for entry in entries])
    return LessonRead(
        lesson_on=day.lesson_on,
        assigned=True,
        articles=[
            LessonArticleRead(
                **entry.model_dump(),
                rule_first=not entry.answered
                and (entry.number not in progress or progress[entry.number].rule_first),
            )
            for entry in entries
        ],
    )
