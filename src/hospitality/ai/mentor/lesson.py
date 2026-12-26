"""«Урок дня» — LLM-часть (spec 0114 §6): вопрос и проверка ходом «Тренировки».

Промпты — `quiz.py`, разбор оценки — `grades.py` (своих нет); статью выбирает урок, а не
`pick_quiz_article`, расписание и диалог ведёт модуль `mentor`. Перед первым куском вопроса —
событие `step`: какой вопрос урока, о какой статье и текст правила, если его показывают до
вопроса. Правило — тело статьи из кодекса, а не текст модели (spec 0110 §4).

Записи — как в «Тренировке» (#966): вопрос — после конца потока, ответ и расписание — до
первого куска проверки.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Collection
from contextlib import aclosing
from datetime import date

from pydantic import BaseModel

from hospitality.ai.gateway import api as gateway
from hospitality.ai.mentor.common import (
    MentorDelta,
    MentorDone,
    MentorEvent,
    MentorProviders,
    MentorStep,
    require_codex,
    require_kazakh_on,
    require_text,
    source_of,
    stream_reply,
    taught_language,
)
from hospitality.ai.mentor.grades import read_grade
from hospitality.ai.mentor.quiz import check_request, question_request
from hospitality.modules.mentor import api as mentor
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


class LessonRule(BaseModel):
    """Правило дословно: текст статьи кодекса и её источник."""

    text: str
    source: str


class LessonStep(MentorStep):
    """Вопрос `number` из `total` и его статья; `rule` пусто — правило прозвучит в разборе (§4).

    Название, правило и вопрос — на `language`; `untranslated` — сотрудник выбрал казахский, а
    проверенного перевода у статьи нет: над вопросом пометка (spec 0116 §5).
    """

    number: int
    total: int
    article_number: str
    article_label: str
    article_title: str
    rule: LessonRule | None
    language: mentor.LearnerLanguage
    untranslated: bool

    @classmethod
    def of(
        cls,
        lesson: mentor.LessonRead,
        entry: mentor.LessonArticleRead,
        article: mentor.CodexArticleRead,
        *,
        language: mentor.LearnerLanguage = mentor.LearnerLanguage.RU,
        untranslated: bool = False,
    ) -> LessonStep:
        text = article.text_in(language)
        return cls(
            number=sum(1 for other in lesson.articles if other.answered) + 1,
            total=len(lesson.articles),
            article_number=article.number,
            article_label=mentor.article_label(article.number, language),
            article_title=text.title,
            rule=LessonRule(text=text.body, source=text.source) if entry.rule_first else None,
            language=language,
            untranslated=untranslated,
        )


class LessonDone(MentorDone):
    """Конец проверки. `graded` ложно — оценку не разобрать: статья придёт завтра."""

    completed: bool
    graded: bool


async def next_lesson_question(
    user_id: uuid.UUID,
    *,
    service_keys: Collection[str],
    today: date,
    providers: MentorProviders | None = None,
    language: mentor.LearnerLanguage = mentor.LearnerLanguage.RU,
) -> AsyncGenerator[MentorEvent, None]:
    """Вопрос по статье, на которой сотрудник остановился в уроке дня `today`.

    `language` — язык занятия; статья без проверенного перевода из урока не выпадает — её
    вопрос по-русски с пометкой (spec 0116 §5). Урок уже пройден или пуст (вторая вкладка,
    назначение сняли) — ERR-MENTOR-003.
    """
    providers = providers or MentorProviders()
    await require_codex()
    lesson = await mentor.open_lesson(user_id, service_keys=service_keys, today=today)
    entry = lesson.current
    article = None if entry is None else await mentor.lesson_article(entry)
    if entry is None or article is None:
        raise AppError(
            code=mentor.ERR_MENTOR_NO_QUIZ_QUESTION,
            message="The lesson has no article to ask about",
            status_code=409,
        )
    taught = await taught_language(article, language)
    yield LessonStep.of(
        lesson, entry, article, language=taught, untranslated=taught is not language
    )
    response: gateway.LlmResponse | None = None
    async with aclosing(stream_reply(question_request(article, taught), providers)) as replies:
        async for item in replies:
            if isinstance(item, MentorDelta):
                yield item
            else:
                response = item
    question = require_text(response, flow="lesson_question")
    await mentor.start_lesson_question(
        user_id,
        lesson_on=lesson.lesson_on,
        entry=entry,
        question=mentor.NewMentorMessage(
            role=mentor.MessageRole.ASSISTANT, text=question, created_at=utc_now()
        ),
        language=taught,
    )
    logger.info(
        "mentor_lesson_question_asked", article_number=article.number, language=taught.value
    )
    yield MentorDone(answer=question, sources=[])


async def check_lesson_answer(
    user_id: uuid.UUID,
    answer: str,
    *,
    providers: MentorProviders | None = None,
    kazakh_on: bool = False,
) -> AsyncGenerator[MentorEvent, None]:
    """Проверка ответа потоком; под проверкой — статья вопроса. `kazakh_on` — как в «Тренировке».

    День берётся из открытого вопроса, а не «сегодня» (`open_lesson_question`): ответ после
    полуночи зачтётся уроку, в котором спросили. Вопроса нет, он уже засчитан или кодекс сменил
    статью — ERR-MENTOR-003, и сотрудник проверки не видит.
    """
    providers = providers or MentorProviders()
    text = answer.strip()
    if not text:
        raise ValueError("check_lesson_answer: пустой ответ")
    answered_at = utc_now()
    asked = await mentor.open_lesson_question(user_id)
    require_kazakh_on(asked.language, kazakh_on=kazakh_on)
    article = asked.article
    request = check_request(article, question=asked.question, answer=text, language=asked.language)
    async with aclosing(stream_reply(request, providers)) as replies:
        head, grade, response = await read_grade(replies, flow="lesson_check")
        if grade is None:
            logger.warning("mentor_lesson_grade_missing", article_number=article.number)
        recorded = await mentor.record_lesson_answer(
            user_id,
            lesson_on=asked.lesson_on,
            article=article,
            answer=mentor.NewMentorMessage(
                role=mentor.MessageRole.USER, text=text, created_at=answered_at
            ),
            grade=grade,
            language=asked.language,
        )
        yield MentorDelta(text=head)
        if response is None:
            async for item in replies:
                if isinstance(item, MentorDelta):
                    yield item
                else:
                    response = item
    verdict = require_text(response, flow="lesson_check")
    await mentor.add_quiz_verdict(
        user_id,
        recorded.conversation_id,
        mentor.NewMentorMessage(
            role=mentor.MessageRole.ASSISTANT,
            text=verdict,
            cited_articles=[article.number],
            created_at=utc_now(),
        ),
    )
    yield LessonDone(
        answer=verdict,
        sources=[source_of(article, await mentor.codex_approval(), asked.language)],
        completed=recorded.lesson.completed,
        graded=grade is not None,
    )
