"""Тест Welcome-тренинга (spec 0118 §7): вопросы курса по порядку, проверяет программа.

Попытка хранит выбранные варианты и отпечаток набора вопросов: сменился набор — попытка
негодна, тест начинается заново. Ход — под блокировкой строки. Повтор того же ответа отдаёт
тот же разбор: на слабом интернете ответ доходит, а разбор теряется.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.welcome_course import (
    Question,
    QuestionText,
    Step,
    questions_digest,
    questions_of,
)
from hospitality.modules.mentor.welcome_models import MentorWelcomeAttempt
from hospitality.modules.mentor.welcome_schemas import (
    WelcomeAnswer,
    WelcomeLearner,
    WelcomeQuestionRead,
    WelcomeStepLink,
    WelcomeTestRead,
)
from hospitality.modules.mentor.welcome_store import (
    LearnerCourse,
    load_learner,
    settle_passed,
    unavailable,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def start_welcome_test(learner: WelcomeLearner, *, pass_percent: int) -> WelcomeTestRead:
    """Начать тест или вернуться к начатому. Свои шаги не пройдены, дорожка не выбрана или
    вопросов нет — ERR-MENTOR-013. Порог — снимок: идущую попытку его смена не трогает."""
    if not 1 <= pass_percent <= 100:
        raise ValueError(f"start_welcome_test: порог {pass_percent} %")
    async with session_scope() as session:
        mine = await load_learner(session, learner)
        if not questions_of(mine.steps) or not mine.steps_done:
            raise unavailable("test_not_open")
        digest = questions_digest(mine.steps)
        mine_open = (
            MentorWelcomeAttempt.user_id == learner.user_id,
            MentorWelcomeAttempt.finished_at.is_(None),
        )
        # Начатая по прежним вопросам попытка не доводится — её место займёт новая.
        await session.execute(
            delete(MentorWelcomeAttempt).where(
                *mine_open, MentorWelcomeAttempt.questions_digest != digest
            )
        )
        await session.execute(
            insert(MentorWelcomeAttempt)
            .values(
                id=uuid.uuid4(),
                user_id=learner.user_id,
                questions_digest=digest,
                pass_percent=pass_percent,
                choices=[],
                started_at=utc_now(),
            )
            .on_conflict_do_nothing()
        )
        attempt = (await session.scalars(select(MentorWelcomeAttempt).where(*mine_open))).one()
        return _read(attempt, mine)


async def answer_welcome_question(
    learner: WelcomeLearner, attempt_id: uuid.UUID, *, turn: int, choice: int
) -> WelcomeAnswer:
    """Засчитать вариант `choice` на вопрос `turn` (с нуля) и, на последнем, подвести итог.

    На отвеченный вопрос: тот же вариант — тот же разбор, другой — ERR-MENTOR-013. Так же —
    вопрос впереди, вариант, которого нет, чужая попытка и сменившийся набор вопросов.
    """
    async with session_scope() as session:
        attempt = await _lock(session, learner.user_id, attempt_id)
        mine = await load_learner(session, learner)
        if attempt.questions_digest != questions_digest(mine.steps):
            raise unavailable("test_changed")
        questions = questions_of(mine.steps)
        answered = len(attempt.choices)
        if not 0 <= turn <= min(answered, len(questions) - 1):
            raise unavailable("wrong_turn")
        step, question = questions[turn]
        if not 0 <= choice < len(question.ru.options):
            raise unavailable("no_such_option")
        if turn < answered:
            if attempt.choices[turn] != choice:
                raise unavailable("already_answered")
        else:
            attempt.choices = [*attempt.choices, choice]
            if len(attempt.choices) == len(questions):
                _finish(attempt, questions)
            await session.flush()
            if attempt.passed:
                await settle_passed(session, learner)
        return WelcomeAnswer(
            correct=choice == question.correct,
            correct_option=question.correct,
            explanation=_text(mine, step, question).explanation,
            step=WelcomeStepLink(key=step.key, title=mine.title(step)),
            test=_read(attempt, mine),
        )


def _finish(attempt: MentorWelcomeAttempt, questions: list[tuple[Step, Question]]) -> None:
    correct = sum(
        choice == question.correct
        for choice, (_, question) in zip(attempt.choices, questions, strict=True)
    )
    # Вниз до целого, как у экзамена: 79,9 % не показываем как «80 %, не сдан».
    attempt.percent = correct * 100 // len(questions)
    attempt.passed = attempt.percent >= attempt.pass_percent
    attempt.finished_at = utc_now()
    logger.info("mentor_welcome_test_finished", percent=attempt.percent, passed=attempt.passed)


async def _lock(
    session: AsyncSession, user_id: uuid.UUID, attempt_id: uuid.UUID
) -> MentorWelcomeAttempt:
    attempt: MentorWelcomeAttempt | None = await session.scalar(
        select(MentorWelcomeAttempt)
        .where(MentorWelcomeAttempt.id == attempt_id, MentorWelcomeAttempt.user_id == user_id)
        .with_for_update()
    )
    if attempt is None:
        raise unavailable("no_such_attempt")
    return attempt


def _read(attempt: MentorWelcomeAttempt, mine: LearnerCourse) -> WelcomeTestRead:
    questions = questions_of(mine.steps)
    turn = len(attempt.choices)
    question = None
    review: dict[str, WelcomeStepLink] = {}
    if attempt.finished_at is None:
        text = _text(mine, *questions[turn])
        question = WelcomeQuestionRead(text=text.text, options=text.options)
    else:
        for choice, (step, asked) in zip(attempt.choices, questions, strict=True):
            if choice != asked.correct:
                review.setdefault(step.key, WelcomeStepLink(key=step.key, title=mine.title(step)))
    return WelcomeTestRead(
        attempt_id=attempt.id,
        turn=turn,
        question_count=len(questions),
        question=question,
        percent=attempt.percent,
        passed=attempt.passed,
        pass_percent=attempt.pass_percent,
        review_steps=tuple(review.values()),
    )


def _text(mine: LearnerCourse, step: Step, question: Question) -> QuestionText:
    return (question.kk if mine.in_kazakh(step.key) else None) or question.ru
