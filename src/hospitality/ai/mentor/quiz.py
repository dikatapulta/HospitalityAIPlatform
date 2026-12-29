"""«Тренировка»: вопрос по статье кодекса и проверка ответа (spec 0048 §5.5).

«Новый вопрос» выбирает статью (глава, тема свободным текстом или любая) и просит
модель задать по ней один практический вопрос. «Проверить» сравнивает ответ
сотрудника со статьёй; первая строка проверки «Оценка: верно / частично верно /
неверно» даёт строку статистики. Оценки нет — она показана, но в статистику не идёт.

Вопрос записывается после конца потока: оборванный вопрос не открывается. Проверка —
наоборот (#966): начало потока копится, пока оценка не разобрана (`read_grade`), оценка
и ответ сотрудника записываются, и только затем сотрудник видит проверку. Иначе обрыв
соединения или «Начать заново» на «Оценка: неверно» стирали бы её из «Где ошибаются».
Текст проверки ложится в диалог после конца потока, как реплики «Спросить».

Голос (spec 0110 §3.2, §5) учит только по утверждённым главам: `QuizDone.approved` говорит
экрану, можно ли по этому вопросу и разбору говорить вслух, а сотруднику с голосом «Любая
тема» спрашивает сначала по утверждённым (`approved_first`).

Язык (spec 0116 §5): при выборе «Қазақша» статья с проверенным переводом спрашивается и
разбирается по-казахски — своими промптами и с казахским текстом, остальные идут по-русски с
пометкой; какой из двух случаев, экран узнаёт из `QuizStep` до первого куска. Вопрос помнит
свой язык, и ответ проверяется на нём, что бы сотрудник ни переключил после.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from typing import Final

from pydantic import BaseModel, Field

from hospitality.ai.gateway import api as gateway
from hospitality.ai.mentor.common import (
    MentorDelta,
    MentorDone,
    MentorEvent,
    MentorProviders,
    MentorStep,
    article_block,
    embed_query,
    ensure_article_embeddings,
    require_codex,
    require_kazakh_on,
    require_text,
    source_of,
    stream_reply,
    taught_language,
)
from hospitality.ai.mentor.grades import read_grade
from hospitality.ai.prompts import load_prompt
from hospitality.modules.mentor import api as mentor
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

QUESTION_PROMPT: Final = "mentor_quiz_question_v1"
# v3 — разбор только по статье, выдуманное правило не «верно», ошибка записи голоса оценку
# не меняет (spec 0110 §4, §6; #1613); v4 — правило о случае, которого в вопросе нет, её не
# снижает (#1619).
CHECK_PROMPT: Final = "mentor_quiz_check_v4"
# Те же правила целиком по-казахски (spec 0116 §5): инструкция и статья на другом языке
# перевешивают просьбу о языке ответа (#812, #1001). kk_v3 — выдуманное правило ищется первым,
# по ссылке «ереже бойынша», с примером: v2 трижды из трёх ставила ему «дұрыс» (#1619).
QUESTION_PROMPT_KK: Final = "mentor_quiz_question_kk_v1"
CHECK_PROMPT_KK: Final = "mentor_quiz_check_kk_v3"
QUESTION_MAX_TOKENS: Final = 300
CHECK_MAX_TOKENS: Final = 500


class QuizTopic(BaseModel):
    """Тема «Нового вопроса»: глава (в том числе глава должности), свободный текст или ничего."""

    chapter_number: int | None = Field(default=None, ge=1)
    text: str | None = Field(default=None, max_length=200)


class QuizStep(MentorStep):
    """Перед вопросом при выборе «Қазақша»: язык вопроса и нужна ли пометка «пока на русском».

    У неутверждённой главы пометки нет: казахский текст ей рано, а «проект» стоит под разбором.
    """

    language: mentor.LearnerLanguage
    untranslated: bool


class QuizDone(MentorDone):
    """Конец хода «Тренировки». `approved` — глава статьи утверждена (`CodexApproval.approves`):
    вопрос и разбор можно слушать, на вопрос — ответить голосом. `language` — язык этого
    текста: на нём его и читают вслух (spec 0116 §7)."""

    approved: bool
    language: mentor.LearnerLanguage


def question_request(
    article: mentor.CodexArticleRead,
    language: mentor.LearnerLanguage = mentor.LearnerLanguage.RU,
) -> gateway.LlmRequest:
    """Запрос вопроса по статье — общий у «Тренировки», урока дня и экзамена (spec 0048 §12)."""
    russian = language is mentor.LearnerLanguage.RU
    return gateway.LlmRequest(
        system=load_prompt(QUESTION_PROMPT if russian else QUESTION_PROMPT_KK).strip(),
        messages=[gateway.LlmMessage(role="user", content=article_block(article, language))],
        max_tokens=QUESTION_MAX_TOKENS,
        purpose="mentor",
    )


def check_request(
    article: mentor.CodexArticleRead,
    *,
    question: str,
    answer: str,
    language: mentor.LearnerLanguage = mentor.LearnerLanguage.RU,
) -> gateway.LlmRequest:
    """Запрос проверки ответа по статье — общий у «Тренировки», урока дня и экзамена."""
    russian = language is mentor.LearnerLanguage.RU
    keys = (
        ("статья", "вопрос", "ответ_сотрудника")
        if russian
        else ("бап", "сұрақ", "қызметкер_жауабы")
    )
    payload = dict(zip(keys, (article_block(article, language), question, answer), strict=True))
    return gateway.LlmRequest(
        system=load_prompt(CHECK_PROMPT if russian else CHECK_PROMPT_KK).strip(),
        messages=[gateway.LlmMessage(role="user", content=json.dumps(payload, ensure_ascii=False))],
        max_tokens=CHECK_MAX_TOKENS,
        purpose="mentor",
    )


async def new_quiz_question(
    user_id: uuid.UUID,
    topic: QuizTopic,
    *,
    providers: MentorProviders | None = None,
    approved_first: bool = False,
    language: mentor.LearnerLanguage = mentor.LearnerLanguage.RU,
) -> AsyncGenerator[MentorEvent, None]:
    """Вопрос потоком; под вопросом источника нет — он выдал бы ответ.

    `language` — язык занятия, который выбрал сотрудник: «Любая тема» спрашивает сначала статьи
    с проверенным переводом. `approved_first` (у сотрудника включён голос) — сначала статьи
    утверждённых глав; нет таких — как без голоса. Названную главу или тему выбор не меняет: по
    проекту сотрудник отвечает текстом, а без перевода — по-русски.
    """
    providers = providers or MentorProviders()
    await require_codex()
    conversation = await mentor.get_conversation(user_id, mentor.ConversationMode.QUIZ)
    recent = conversation.quiz_recent_articles if conversation else []
    article = await _pick_article(
        topic, recent, providers=providers, approved_first=approved_first, language=language
    )
    taught = await taught_language(article, language)
    if language is not mentor.LearnerLanguage.RU:
        approval = await mentor.codex_approval()
        yield QuizStep(
            language=taught,
            untranslated=taught is not language and approval.approves(article.chapter_number),
        )
    response: gateway.LlmResponse | None = None
    async with aclosing(stream_reply(question_request(article, taught), providers)) as replies:
        async for item in replies:
            if isinstance(item, MentorDelta):
                yield item
            else:
                response = item
    question = require_text(response, flow="quiz_question")
    await mentor.start_quiz_question(
        user_id,
        article_number=article.number,
        question=mentor.NewMentorMessage(
            role=mentor.MessageRole.ASSISTANT, text=question, created_at=utc_now()
        ),
        language=taught,
    )
    logger.info("mentor_quiz_question_asked", article_number=article.number, language=taught.value)
    approval = await mentor.codex_approval()
    yield QuizDone(
        answer=question,
        sources=[],
        approved=approval.approves(article.chapter_number),
        language=taught,
    )


async def _pick_article(
    topic: QuizTopic,
    recent: Sequence[str],
    *,
    providers: MentorProviders,
    approved_first: bool,
    language: mentor.LearnerLanguage,
) -> mentor.CodexArticleRead:
    near: list[float] | None = None
    if topic.text and topic.text.strip():
        await ensure_article_embeddings(providers)
        near = await embed_query(topic.text.strip(), providers)
    article: mentor.CodexArticleRead | None = None
    if near is None and topic.chapter_number is None:
        if language is not mentor.LearnerLanguage.RU:
            article = await mentor.pick_translated_article(exclude=recent)
        if article is None and approved_first:
            article = await mentor.pick_quiz_article(
                chapter_number=None, near=None, exclude=recent, approved_only=True
            )
    if article is None:
        article = await mentor.pick_quiz_article(
            chapter_number=topic.chapter_number, near=near, exclude=recent
        )
    if article is None:  # в выбранной главе статей нет (кодекс перезагружен) — любая
        article = await mentor.pick_quiz_article(chapter_number=None, near=near, exclude=recent)
    if article is None:  # pragma: no cover — у загруженного кодекса статьи есть всегда
        raise AppError(
            code=mentor.ERR_MENTOR_CODEX_MISSING, message="Codex has no articles", status_code=409
        )
    return article


async def check_quiz_answer(
    user_id: uuid.UUID,
    answer: str,
    *,
    providers: MentorProviders | None = None,
    kazakh_on: bool = False,
) -> AsyncGenerator[MentorEvent, None]:
    """Проверка ответа потоком; под проверкой — статья, по которой был вопрос.

    `kazakh_on` — казахский у отеля включён: выключен — казахский вопрос уже не открыт.

    Оценка и ответ записаны до первого куска (`read_grade`); вопрос уже засчитан
    (ответ из второй вкладки), нет открытого вопроса, его статьи больше нет в кодексе или
    перевод казахского вопроса потерял отметку — ERR-MENTOR-003, и проверки сотрудник не видит.
    """
    providers = providers or MentorProviders()
    text = answer.strip()
    if not text:
        raise ValueError("check_quiz_answer: пустой ответ")
    answered_at = utc_now()
    asked = await mentor.active_quiz_question(user_id)
    require_kazakh_on(asked.language, kazakh_on=kazakh_on)
    article = (await mentor.get_articles([asked.article_number])).get(asked.article_number)
    if article is None:
        raise AppError(
            code=mentor.ERR_MENTOR_NO_QUIZ_QUESTION,
            message="Training question refers to an article that is no longer in the codex",
            status_code=409,
        )
    request = check_request(article, question=asked.text, answer=text, language=asked.language)
    async with aclosing(stream_reply(request, providers)) as replies:
        head, grade, response = await read_grade(replies, flow="quiz_check")
        if grade is None:
            logger.warning("mentor_quiz_grade_missing", article_number=article.number)
        conversation_id = await mentor.record_quiz_answer(
            user_id,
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
    verdict = require_text(response, flow="quiz_check")
    await mentor.add_quiz_verdict(
        user_id,
        conversation_id,
        mentor.NewMentorMessage(
            role=mentor.MessageRole.ASSISTANT,
            text=verdict,
            cited_articles=[article.number],
            created_at=utc_now(),
        ),
    )
    approval = await mentor.codex_approval()
    yield QuizDone(
        answer=verdict,
        sources=[source_of(article, approval, asked.language)],
        approved=approval.approves(article.chapter_number),
        language=asked.language,
    )
