"""Диалоги сотрудника, вопрос «Тренировки» и оценки (spec 0048 §4–5).

Открытый диалог — один на `(user_id, mode)`; создаётся при первой записи (`INSERT …
ON CONFLICT DO NOTHING`, затем `FOR UPDATE`), так что две вкладки одного сотрудника не
плодят второй. Закрывает диалог только отправленная идея (`ideas.py`, spec 0071 §3):
«Наставник» и «Тренировка» видят, пишут и удаляют лишь открытый. Реплики модели пишутся
только после конца потока ответа (§5.4): вызывающий передаёт их готовыми; оценка
«Тренировки» и ответ сотрудника — до показа проверки (#966). Диалог
читает только его хозяин — `user_id` в каждом запросе; права (кто вправе видеть
статистику) режет кабинет.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.ideas import delete_expired_ideas
from hospitality.modules.mentor.lesson_upkeep import delete_expired_lesson_days
from hospitality.modules.mentor.models import (
    ConversationMode,
    LearnerLanguage,
    MentorConversation,
    MentorMessage,
    MentorQuizAnswer,
    MessageRole,
    QuizGrade,
)
from hospitality.modules.mentor.schemas import (
    CodexArticleRead,
    ConversationRead,
    MentorMessageRead,
    MentorRetentionStats,
    NewMentorMessage,
    QuizQuestion,
)
from hospitality.modules.mentor.service import get_articles
from hospitality.modules.mentor.translations import still_translated, translated_articles
from hospitality.modules.mentor.unanswered import delete_unanswered_before
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_MENTOR_NO_QUIZ_QUESTION = "ERR-MENTOR-003"

# Сколько последних статей «Тренировка» не повторяет (spec 0048 §5).
QUIZ_NO_REPEAT: Final = 6


async def get_conversation(user_id: uuid.UUID, mode: ConversationMode) -> ConversationRead | None:
    """Открытый диалог сотрудника в режиме со всеми репликами по порядку; `None` — его нет."""
    async with session_scope() as session:
        conversation = await session.scalar(_conversation_query(user_id, mode))
        if conversation is None:
            return None
        return await _read(session, conversation)


async def append_messages(
    user_id: uuid.UUID, mode: ConversationMode, messages: Sequence[NewMentorMessage]
) -> ConversationRead:
    """Дописать реплики в диалог (создав его) и вернуть диалог целиком."""
    async with session_scope() as session:
        conversation = await _lock_conversation(session, user_id, mode)
        _add_messages(session, conversation, messages)
        await session.flush()
        return await _read(session, conversation)


async def compact_history(
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    *,
    message_ids: Sequence[uuid.UUID],
    summary: str,
) -> None:
    """Пересказать старые реплики в резюме: оно заменяет прежнее, реплики помечаются.

    Реплики остаются у сотрудника в диалоге до срока ретеншна, но в историю для
    модели больше не идут (`ConversationRead.history`). Резюме пишется только в
    диалог `conversation_id`, чьи реплики пересказаны, а не в «диалог режима»:
    сотрудник нажал «Начать заново», пока модель писала резюме, и следом задал
    вопрос — новый диалог уже есть, но резюме стёртого разговора в него не попадёт
    (§5.6, PII_REGISTRY). Диалога нет — резюме не записывается.
    """
    async with session_scope() as session:
        conversation = await session.scalar(
            select(MentorConversation)
            .where(
                MentorConversation.id == conversation_id,
                MentorConversation.user_id == user_id,
            )
            .with_for_update()
        )
        if conversation is None:
            logger.info("mentor_summary_skipped", reason="conversation_reset")
            return
        conversation.summary = summary
        conversation.summary_updated_at = utc_now()
        await session.execute(
            update(MentorMessage)
            .where(
                MentorMessage.conversation_id == conversation.id,
                MentorMessage.id.in_(message_ids),
            )
            .values(in_summary=True)
        )


async def start_quiz_question(
    user_id: uuid.UUID,
    *,
    article_number: str,
    question: NewMentorMessage,
    language: LearnerLanguage = LearnerLanguage.RU,
) -> None:
    """Запомнить вопрос «Тренировки», его статью и язык; статья уходит в недавние."""
    async with session_scope() as session:
        await put_question(
            session,
            user_id,
            ConversationMode.QUIZ,
            article_number=article_number,
            question=question,
            language=language,
        )


async def put_question(  # noqa: PLR0913 — вопрос: чей, где, о чём, текст и язык
    session: AsyncSession,
    user_id: uuid.UUID,
    mode: ConversationMode,
    *,
    article_number: str,
    question: NewMentorMessage,
    language: LearnerLanguage,
) -> None:
    """Открыть вопрос в диалоге «Тренировки» или «Урока дня»; прежний вопрос сменяется."""
    conversation = await _lock_conversation(session, user_id, mode)
    conversation.quiz_article_number = article_number
    conversation.quiz_question = question.text
    conversation.quiz_language = language
    recent = [n for n in conversation.quiz_recent_articles if n != article_number]
    conversation.quiz_recent_articles = [*recent, article_number][-QUIZ_NO_REPEAT:]
    _add_messages(session, conversation, [question])


async def take_answer(
    session: AsyncSession,
    user_id: uuid.UUID,
    mode: ConversationMode,
    *,
    article_number: str,
    answer: NewMentorMessage,
) -> uuid.UUID:
    """Снять открытый вопрос и записать ответ сотрудника; вернуть диалог.

    Вопрос сменился или уже засчитан (новый вопрос или ответ в другой вкладке) —
    ERR-MENTOR-003: оценка относилась бы не к тому вопросу.
    """
    conversation = await _lock_conversation(session, user_id, mode)
    if conversation.quiz_article_number != article_number:
        raise no_quiz_question()
    conversation.quiz_article_number = None
    conversation.quiz_question = None
    conversation.quiz_language = None
    _add_messages(session, conversation, [answer])
    return conversation.id


async def open_quiz_question(user_id: uuid.UUID) -> QuizQuestion | None:
    """Вопрос «Тренировки», на который ещё можно ответить; `None` — его нет.

    Казахский вопрос, чей перевод потерял отметку, — уже не вопрос (spec 0116 §5): проверили
    бы ответ по тексту, который никто не сверил.
    """
    conversation = await get_conversation(user_id, ConversationMode.QUIZ)
    if (
        conversation is None
        or conversation.quiz_article_number is None
        or conversation.quiz_question is None
    ):
        return None
    question = QuizQuestion(
        article_number=conversation.quiz_article_number,
        text=conversation.quiz_question,
        language=conversation.quiz_language,
    )
    if question.language is LearnerLanguage.KK:
        articles = await get_articles([question.article_number])
        if not await translated_articles(articles.values()):
            return None
    return question


async def active_quiz_question(user_id: uuid.UUID) -> QuizQuestion:
    """Открытый вопрос «Тренировки»; его нет — ERR-MENTOR-003."""
    question = await open_quiz_question(user_id)
    if question is None:
        raise no_quiz_question()
    return question


async def record_quiz_answer(
    user_id: uuid.UUID,
    *,
    article: CodexArticleRead,
    answer: NewMentorMessage,
    grade: QuizGrade | None,
    language: LearnerLanguage = LearnerLanguage.RU,
) -> uuid.UUID:
    """Засчитать ответ до показа проверки: снять вопрос, записать ответ сотрудника и
    оценку (если она разобрана); вернуть диалог — в него ляжет проверка (`add_quiz_verdict`).

    Оценка пишется раньше, чем сотрудник её увидит (#966): иначе обрыв соединения или
    «Начать заново» посреди проверки стирали бы «неверно» из «Где ошибаются». Вопрос
    сменился или уже засчитан — ERR-MENTOR-003 (`take_answer`); так же, если за время
    проверки казахский текст вопроса потерял отметку.
    """
    async with session_scope() as session:
        if language is LearnerLanguage.KK and not await still_translated(session, article):
            raise no_quiz_question()
        conversation_id = await take_answer(
            session,
            user_id,
            ConversationMode.QUIZ,
            article_number=article.number,
            answer=answer,
        )
        if grade is not None:
            session.add(
                MentorQuizAnswer(
                    user_id=user_id,
                    article_number=article.number,
                    chapter_number=article.chapter_number,
                    chapter_title=article.chapter_title,
                    grade=grade,
                )
            )
    logger.info("mentor_quiz_answered", article_number=article.number, grade=grade and grade.value)
    return conversation_id


async def add_quiz_verdict(
    user_id: uuid.UUID, conversation_id: uuid.UUID, verdict: NewMentorMessage
) -> bool:
    """Дописать проверку, показанную целиком, в диалог засчитанного ответа.

    Диалога уже нет («Начать заново» посреди проверки) — `False`: новый ради одной
    проверки не создаётся, оценка остаётся в статистике.
    """
    async with session_scope() as session:
        conversation = await session.scalar(
            select(MentorConversation)
            .where(
                MentorConversation.id == conversation_id,
                MentorConversation.user_id == user_id,
                MentorConversation.closed_at.is_(None),
            )
            .with_for_update()
        )
        if conversation is None:
            logger.info("mentor_quiz_verdict_skipped", reason="conversation_reset")
            return False
        _add_messages(session, conversation, [verdict])
    return True


async def delete_conversation(user_id: uuid.UUID, mode: ConversationMode) -> bool:
    """«Начать заново» (spec 0048 §5.6): открытый диалог режима целиком, с черновиком идеи
    (каскад); отправленные идеи и их диалоги не трогает (spec 0071 §3). `False` — его не было.
    """
    async with session_scope() as session:
        result = cast(
            "CursorResult[Any]",
            await session.execute(
                delete(MentorConversation).where(
                    MentorConversation.user_id == user_id,
                    MentorConversation.mode == mode,
                    MentorConversation.closed_at.is_(None),
                )
            ),
        )
    return bool(result.rowcount)


async def delete_expired_mentor_texts(*, created_before: datetime) -> MentorRetentionStats:
    """Ретеншн (spec 0048 §4, spec 0071 §8): реплики, резюме и черновики идей старше
    границы, отправленные идеи — старше своего срока. Идемпотентна.

    Срок реплик тот же, что у текстов гостя (spec 0032), — зовёт тот же проход воркера.
    Резюме обнуляется по самой старой реплике, которую оно пересказывает, а не по
    времени записи: новое резюме собирается из прежнего, и текст реплики старше срока
    жил бы в нём, пока сотрудник спрашивает (ревью PR #512, Н-2). Пересказанные
    реплики (`in_summary`) лежат в диалоге до этого же прохода, поэтому резюме
    обнуляется раньше, чем они удаляются. Оценки «Тренировки» текста не содержат и
    живут, пока живёт учётка. Вопросы «Без ответа» (spec 0110 §3.3) уходят тем же сроком,
    составы «Урока дня» — своим, 30 дней (spec 0114 §10).
    """
    async with session_scope() as session:
        retells_expired = select(MentorMessage.conversation_id).where(
            MentorMessage.in_summary.is_(True), MentorMessage.created_at < created_before
        )
        cleared = cast(
            "CursorResult[Any]",
            await session.execute(
                update(MentorConversation)
                .where(
                    MentorConversation.summary.is_not(None),
                    or_(
                        MentorConversation.summary_updated_at < created_before,
                        MentorConversation.id.in_(retells_expired),
                    ),
                )
                .values(summary=None, summary_updated_at=None)
            ),
        )
        deleted = cast(
            "CursorResult[Any]",
            await session.execute(
                delete(MentorMessage).where(MentorMessage.created_at < created_before)
            ),
        )
        ideas_deleted = await delete_expired_ideas(session, drafts_before=created_before)
        unanswered_deleted = await delete_unanswered_before(session, created_before)
        lesson_days_deleted = await delete_expired_lesson_days(session)
    return MentorRetentionStats(
        messages_deleted=deleted.rowcount or 0,
        summaries_cleared=cleared.rowcount or 0,
        ideas_deleted=ideas_deleted,
        unanswered_deleted=unanswered_deleted,
        lesson_days_deleted=lesson_days_deleted,
    )


def _conversation_query(user_id: uuid.UUID, mode: ConversationMode) -> Any:
    return select(MentorConversation).where(
        MentorConversation.user_id == user_id,
        MentorConversation.mode == mode,
        MentorConversation.closed_at.is_(None),
    )


async def _lock_conversation(
    session: AsyncSession, user_id: uuid.UUID, mode: ConversationMode
) -> MentorConversation:
    now = utc_now()
    await session.execute(
        insert(MentorConversation)
        .values(id=uuid.uuid4(), user_id=user_id, mode=mode, created_at=now, updated_at=now)
        # Предикат обязателен: без него Postgres не находит частичный индекс (0063).
        .on_conflict_do_nothing(
            index_elements=["tenant_id", "user_id", "mode"],
            index_where=MentorConversation.closed_at.is_(None),
        )
    )
    conversation = await session.scalar(_conversation_query(user_id, mode).with_for_update())
    if conversation is None:  # pragma: no cover — строку только что вставили или она была
        raise RuntimeError("mentor conversation vanished under lock")
    return cast(MentorConversation, conversation)


def _add_messages(
    session: AsyncSession, conversation: MentorConversation, messages: Sequence[NewMentorMessage]
) -> None:
    session.add_all(
        MentorMessage(
            conversation_id=conversation.id,
            role=message.role,
            text=message.text,
            cited_articles=list(message.cited_articles),
            created_at=message.created_at,
        )
        for message in messages
    )
    conversation.updated_at = utc_now()


async def _read(session: AsyncSession, conversation: MentorConversation) -> ConversationRead:
    rows = await session.scalars(
        select(MentorMessage)
        .where(MentorMessage.conversation_id == conversation.id)
        # Вопрос и ответ одного хода могут совпасть по времени до микросекунды:
        # тогда вопрос сотрудника — первым.
        .order_by(MentorMessage.created_at, MentorMessage.role != MessageRole.USER)
    )
    return ConversationRead(
        id=conversation.id,
        mode=conversation.mode,
        summary=conversation.summary,
        quiz_article_number=conversation.quiz_article_number,
        quiz_question=conversation.quiz_question,
        quiz_language=conversation.quiz_language or LearnerLanguage.RU,
        quiz_recent_articles=list(conversation.quiz_recent_articles),
        messages=[MentorMessageRead.model_validate(row) for row in rows],
    )


def no_quiz_question() -> AppError:
    return AppError(
        code=ERR_MENTOR_NO_QUIZ_QUESTION,
        message="No active question: ask for a new one",
        status_code=409,
    )
