"""«Урок дня» сотрудника (spec 0114 §3–4, §6): пул статей, состав дня, вопрос и зачёт ответа.

Состав собирается при первом открытии дня и до конца дня не меняется; сбрасывает его только
новая редакция кодекса (`lesson_upkeep.sync_lessons`). Сборка состава и зачёт берут строку
кодекса `FOR SHARE`: загрузка держит её до конца, и урок не соберётся и не зачтётся по статьям,
которые она в этот миг меняет. День и службы сотрудника передаёт вызывающий: пояс отеля и учётки
модуль не знает.

Вопрос, ответ и проверка — реплики диалога режима `lesson`; порядок блокировок один: кодекс,
день, диалог.

Расписание одно на статью, а не на язык (spec 0116 §6): состав дня собирается по русскому тексту,
а повторение помнит язык последнего показа и отпечаток показанного — по нему сверка редакций
вернёт статью тому, кто учил её по исправленному потом переводу.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.codex import CodexApproval
from hospitality.modules.mentor.dialogs import no_quiz_question, put_question, take_answer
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
from hospitality.modules.mentor.lesson_schemas import (
    LessonAnswered,
    LessonArticleRead,
    LessonAssignmentRead,
    LessonEntry,
    LessonQuestion,
    LessonRead,
)
from hospitality.modules.mentor.models import (
    ConversationMode,
    LearnerLanguage,
    MentorCodex,
    MentorCodexArticle,
    MentorConversation,
    QuizGrade,
)
from hospitality.modules.mentor.schemas import CodexArticleRead, NewMentorMessage
from hospitality.modules.mentor.service import QUIZ_MIN_ARTICLE_CHARS, approval_in
from hospitality.modules.mentor.translations import still_translated
from hospitality.shared.db import session_scope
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


async def lesson_article(entry: LessonEntry) -> CodexArticleRead | None:
    """Статья урока в нынешнем кодексе; под её номером уже другой текст — `None`.

    В пройденном уроке после новой редакции номера прежние (§5): по номеру без отпечатка
    сотрудник увидел бы название чужой статьи.
    """
    async with session_scope() as session:
        return await _article_of(session, entry)


async def start_lesson_question(
    user_id: uuid.UUID,
    *,
    lesson_on: date,
    entry: LessonEntry,
    question: NewMentorMessage,
    language: LearnerLanguage = LearnerLanguage.RU,
) -> None:
    """Открыть вопрос по статье `entry` урока дня `lesson_on`; `language` — на чём он задан.

    Пока модель писала вопрос, на статью ответили в другой вкладке или кодекс сменил её
    текст — ERR-MENTOR-003: вопрос остался бы не о том, что спросит урок.
    """
    asked = LessonEntry(number=entry.number, digest=entry.digest)
    async with session_scope() as session:
        await _hold_codex(session)
        await _waiting(session, user_id, lesson_on, asked)
        await put_question(
            session,
            user_id,
            ConversationMode.LESSON,
            article_number=entry.number,
            question=question,
            language=language,
        )


async def open_lesson_question(user_id: uuid.UUID) -> LessonQuestion:
    """Открытый вопрос урока; его нет, статья сменилась или у казахского вопроса перевод
    потерял отметку — ERR-MENTOR-003.

    День вопроса — последний урок, где его статья ждёт ответа, а не «сегодня»: спросили до
    полуночи, ответили после (ночная смена) — ответ зачтётся тому уроку, в котором спросили.
    """
    async with session_scope() as session:
        conversation = await session.scalar(
            select(MentorConversation).where(
                MentorConversation.user_id == user_id,
                MentorConversation.mode == ConversationMode.LESSON,
                MentorConversation.closed_at.is_(None),
            )
        )
        if conversation is None or conversation.quiz_question is None:
            raise no_quiz_question()
        number = conversation.quiz_article_number
        day = await session.scalar(
            select(MentorLessonDay)
            .where(
                MentorLessonDay.user_id == user_id,
                MentorLessonDay.articles.contains([{"number": number, "answered": False}]),
            )
            .order_by(MentorLessonDay.lesson_on.desc())
            .limit(1)
        )
        if day is None:
            raise no_quiz_question()
        entry = next(entry for entry in _entries(day) if entry.number == number)
        article = await _article_of(session, entry)
        language = conversation.quiz_language or LearnerLanguage.RU
        if article is None or not await _shown_as_is(session, article, language):
            raise no_quiz_question()
        return LessonQuestion(
            lesson_on=day.lesson_on,
            article=article,
            question=conversation.quiz_question,
            language=language,
        )


async def record_lesson_answer(
    user_id: uuid.UUID,
    *,
    lesson_on: date,
    article: CodexArticleRead,
    answer: NewMentorMessage,
    grade: QuizGrade | None,
    language: LearnerLanguage = LearnerLanguage.RU,
) -> LessonAnswered:
    """Зачесть ответ урока дня `lesson_on` и назначить статье следующий показ (§4).

    `article` — статья, по которой проверяли ответ, `language` — на каком языке. Её в уроке
    нет, вопрос не открыт, ответ уже зачтён, за время проверки кодекс сменил её текст или
    перевод потерял отметку — ERR-MENTOR-003: оценка была бы не о том. `grade=None` — оценку
    модели не разобрать: день статья закрывает, а придёт она завтра. Ответ сотрудника пишется
    той же транзакцией — до показа проверки (#966).
    """
    digest = article_digest(article.title, article.body, article.source)
    asked = LessonEntry(number=article.number, digest=digest)
    async with session_scope() as session:
        await _hold_codex(session)
        day = await _waiting(session, user_id, lesson_on, asked)
        if not await _shown_as_is(session, article, language):
            raise no_quiz_question()
        conversation_id = await take_answer(
            session,
            user_id,
            ConversationMode.LESSON,
            article_number=article.number,
            answer=answer,
        )
        entries = _entries(day)
        answered = LessonEntry(number=article.number, digest=digest, answered=True, grade=grade)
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
        item.language = language
        item.article_digest = _shown_digest(article, language)
        await session.flush()
        lesson = await _read(session, day)
        step = item.step
    logger.info(
        "mentor_lesson_answered",
        article_number=article.number,
        grade=grade and grade.value,
        step=step.value,
        completed=lesson.completed,
    )
    return LessonAnswered(lesson=lesson, conversation_id=conversation_id)


async def _shown_as_is(
    session: AsyncSession, article: CodexArticleRead, language: LearnerLanguage
) -> bool:
    """Текст, по которому спросили, и сейчас тот, что показывают: у казахского перевод проверен.
    Русский текст сверяет отпечаток состава дня (`_waiting`, `_article_of`)."""
    return language is LearnerLanguage.RU or await still_translated(session, article)


def _shown_digest(article: CodexArticleRead, language: LearnerLanguage) -> str:
    pair = article.pair_digest if language is LearnerLanguage.KK else None
    return pair or article_digest(article.title, article.body, article.source)


async def _hold_codex(session: AsyncSession) -> None:
    await session.execute(select(MentorCodex.id).with_for_update(read=True))


async def _waiting(
    session: AsyncSession, user_id: uuid.UUID, lesson_on: date, asked: LessonEntry
) -> MentorLessonDay:
    """День под блокировкой, пока статья ждёт в нём ответа, а текст её в кодексе прежний."""
    day = await _day(session, user_id, lesson_on, lock=True)
    waits = day is not None and asked in _entries(day)
    if day is None or not waits or await _article_of(session, asked) is None:
        raise no_quiz_question()
    return day


async def _article_of(session: AsyncSession, entry: LessonEntry) -> CodexArticleRead | None:
    row = await session.scalar(
        select(MentorCodexArticle).where(MentorCodexArticle.number == entry.number)
    )
    if row is None or article_digest(row.title, row.body, row.source) != entry.digest:
        return None
    return CodexArticleRead.model_validate(row)


def _entries(day: MentorLessonDay) -> list[LessonEntry]:
    return [LessonEntry.model_validate(row) for row in day.articles]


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
    rows = await session.scalars(
        select(MentorLessonAssignment).where(MentorLessonAssignment.archived_at.is_(None))
    )
    chapters = {
        (chapter.number, chapter.title)
        for assignment in map(LessonAssignmentRead.model_validate, rows)
        if assignment.is_for(service_keys)
        for chapter in assignment.chapters
    }
    if not chapters:
        return []
    return await taught_articles(session, chapters, await approval_in(session))


async def taught_articles(
    session: AsyncSession, chapters: Collection[tuple[int, str]], approval: CodexApproval
) -> list[str]:
    """Номера статей, которым учат главы `chapters` («номер, название»), по порядку кодекса."""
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
        if (chapter, title) in chapters and approval.approves(chapter)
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
    entries = _entries(day)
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
