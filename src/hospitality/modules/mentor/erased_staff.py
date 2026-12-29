"""«Наставник» стёртой учётки (spec 0105 §2.2) — шаг прохода ретеншна.

То же, что рунбук subject-requests-staff §5 удаляет по обращению: диалоги «Спросить»,
«Тренировка» и «Урок дня» (реплики — каскадом), оценки «Тренировки», экзамены, отметки
«Неточность в статье», расписание повторений и дни урока (spec 0114 §10), выбранный язык
занятия (spec 0116 §9), прогресс Welcome-тренинга (spec 0118 §9). Идеи и интервью остаются —
это предложения отелю, их тексты уходят своим сроком.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, cast

from sqlalchemy import delete
from sqlalchemy.engine import CursorResult

from hospitality.modules.mentor.learner import MentorLearnerSettings
from hospitality.modules.mentor.lesson_models import MentorLessonDay, MentorLessonItem
from hospitality.modules.mentor.models import (
    ConversationMode,
    MentorArticleFlag,
    MentorConversation,
    MentorExamAttempt,
    MentorQuizAnswer,
)
from hospitality.modules.mentor.welcome_models import (
    MentorWelcomeAttempt,
    MentorWelcomeLearner,
    MentorWelcomeStep,
    MentorWelcomeTask,
)
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def delete_erased_staff_learning(user_ids: Collection[uuid.UUID]) -> int:
    """Удалить учёбу учёток `user_ids` в текущем отеле; вернуть число строк (без реплик).
    Под `tenant_context` вызывающего; идемпотентна."""
    statements = (
        delete(MentorConversation).where(
            MentorConversation.user_id.in_(user_ids),
            MentorConversation.mode.in_(
                (ConversationMode.ASK, ConversationMode.QUIZ, ConversationMode.LESSON)
            ),
        ),
        delete(MentorQuizAnswer).where(MentorQuizAnswer.user_id.in_(user_ids)),
        delete(MentorExamAttempt).where(MentorExamAttempt.user_id.in_(user_ids)),
        delete(MentorArticleFlag).where(MentorArticleFlag.user_id.in_(user_ids)),
        delete(MentorLessonItem).where(MentorLessonItem.user_id.in_(user_ids)),
        delete(MentorLessonDay).where(MentorLessonDay.user_id.in_(user_ids)),
        delete(MentorLearnerSettings).where(MentorLearnerSettings.user_id.in_(user_ids)),
        delete(MentorWelcomeLearner).where(MentorWelcomeLearner.user_id.in_(user_ids)),
        delete(MentorWelcomeStep).where(MentorWelcomeStep.user_id.in_(user_ids)),
        delete(MentorWelcomeAttempt).where(MentorWelcomeAttempt.user_id.in_(user_ids)),
        delete(MentorWelcomeTask).where(MentorWelcomeTask.user_id.in_(user_ids)),
    )
    deleted = 0
    async with session_scope() as session:
        for statement in statements:
            deleted += cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0
    if deleted:
        logger.info("mentor_erased_staff_learning_deleted", deleted=deleted)
    return deleted
