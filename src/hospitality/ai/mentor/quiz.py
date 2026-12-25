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
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Final

from pydantic import BaseModel, Field

from hospitality.ai.gateway import api as gateway
from hospitality.ai.mentor.common import (
    MentorDelta,
    MentorDone,
    MentorEvent,
    MentorProviders,
    article_block,
    embed_query,
    ensure_article_embeddings,
    require_codex,
    require_text,
    source_of,
    stream_reply,
)
from hospitality.ai.prompts import load_prompt
from hospitality.modules.mentor import api as mentor
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_mentor_turn_failure

logger = get_logger(module=__name__)

QUESTION_PROMPT: Final = "mentor_quiz_question_v1"
# v3 — разбор только по статье, выдуманное правило не «верно», ошибка записи голоса оценку
# не меняет (spec 0110 §4, §6; #1613).
CHECK_PROMPT: Final = "mentor_quiz_check_v3"
QUESTION_MAX_TOKENS: Final = 300
CHECK_MAX_TOKENS: Final = 500

# Та же строка, что у цветной метки в чате «Наставника» (`quiz_stats.py`): считаем
# то, что увидел сотрудник. Звёздочки — модель иногда выделяет оценку жирным.
_GRADE = re.compile(r"^\s*\**Оценка:?\**\s*\**(частично верно|неверно|верно)", re.IGNORECASE)
_GRADES: Final = {
    "верно": mentor.QuizGrade.CORRECT,
    "частично верно": mentor.QuizGrade.PARTIAL,
    "неверно": mentor.QuizGrade.WRONG,
}
# Столько знаков начала проверки без строки оценки — её там нет: сама строка короче
# («**Оценка:** частично верно» — 26 знаков), запас — на пробелы и разметку.
GRADE_LOOKAHEAD_CHARS: Final = 64


class QuizTopic(BaseModel):
    """Тема «Нового вопроса»: глава (в том числе глава должности), свободный текст или ничего."""

    chapter_number: int | None = Field(default=None, ge=1)
    text: str | None = Field(default=None, max_length=200)


class QuizDone(MentorDone):
    """Конец хода «Тренировки». `approved` — глава статьи утверждена (`CodexApproval.approves`):
    вопрос и разбор можно слушать, на вопрос — ответить голосом."""

    approved: bool


def parse_grade(verdict: str) -> mentor.QuizGrade | None:
    """«Оценка: частично верно…» → `PARTIAL`; оценки в начале текста нет — `None`."""
    match = _GRADE.match(verdict)
    return _GRADES[match.group(1).lower()] if match else None


async def read_grade(
    replies: AsyncIterator[MentorDelta | gateway.LlmResponse], *, flow: str
) -> tuple[str, mentor.QuizGrade | None, gateway.LlmResponse | None]:
    """Начало проверки, пока сотрудник его не видел: `(текст, оценка, ответ модели)`.

    Куски копятся, пока строка «Оценка: …» не разобрана или пока не ясно, что её нет
    (`GRADE_LOOKAHEAD_CHARS` знаков без неё), либо пока поток не кончился — тогда
    третьим идёт ответ модели, а текст — весь ответ. Разобранная оценка дальше не
    меняется: варианты различаются первой буквой. Пустой ответ — ERR-AI-003 до записи.
    Оценки нет — отказ в счёт линии алертера ERR-OPS-021 (#1050): ответ не засчитан, а
    сотрудник этого не знает.
    """
    head = ""
    response: gateway.LlmResponse | None = None
    async for item in replies:
        if not isinstance(item, MentorDelta):
            response = item
            break
        head += item.text
        if _GRADE.match(head) or len(head.lstrip()) >= GRADE_LOOKAHEAD_CHARS:
            return head, _graded(head, flow), None
    verdict = require_text(response, flow=flow)
    return verdict, _graded(verdict, flow), response


def _graded(verdict: str, flow: str) -> mentor.QuizGrade | None:
    grade = parse_grade(verdict)
    if grade is None:
        record_mentor_turn_failure(flow, "ungraded")
    return grade


def question_request(article: mentor.CodexArticleRead) -> gateway.LlmRequest:
    """Запрос вопроса по статье — общий у «Тренировки» и экзамена (spec 0048 §12)."""
    return gateway.LlmRequest(
        system=load_prompt(QUESTION_PROMPT).strip(),
        messages=[gateway.LlmMessage(role="user", content=article_block(article))],
        max_tokens=QUESTION_MAX_TOKENS,
        purpose="mentor",
    )


def check_request(
    article: mentor.CodexArticleRead, *, question: str, answer: str
) -> gateway.LlmRequest:
    """Запрос проверки ответа по статье — общий у «Тренировки» и экзамена."""
    payload = {"статья": article_block(article), "вопрос": question, "ответ_сотрудника": answer}
    return gateway.LlmRequest(
        system=load_prompt(CHECK_PROMPT).strip(),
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
) -> AsyncGenerator[MentorEvent, None]:
    """Вопрос потоком; под вопросом источника нет — он выдал бы ответ.

    `approved_first` (у сотрудника включён голос) — «Любая тема» выбирает из утверждённых
    глав; нет таких — как без голоса. Названную главу или тему выбор не меняет: по проекту
    сотрудник отвечает текстом.
    """
    providers = providers or MentorProviders()
    await require_codex()
    conversation = await mentor.get_conversation(user_id, mentor.ConversationMode.QUIZ)
    recent = conversation.quiz_recent_articles if conversation else []
    near: list[float] | None = None
    if topic.text and topic.text.strip():
        await ensure_article_embeddings(providers)
        near = await embed_query(topic.text.strip(), providers)
    article: mentor.CodexArticleRead | None = None
    if approved_first and near is None and topic.chapter_number is None:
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
    response: gateway.LlmResponse | None = None
    async with aclosing(stream_reply(question_request(article), providers)) as replies:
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
    )
    logger.info("mentor_quiz_question_asked", article_number=article.number)
    approval = await mentor.codex_approval()
    yield QuizDone(answer=question, sources=[], approved=approval.approves(article.chapter_number))


async def check_quiz_answer(
    user_id: uuid.UUID, answer: str, *, providers: MentorProviders | None = None
) -> AsyncGenerator[MentorEvent, None]:
    """Проверка ответа потоком; под проверкой — статья, по которой был вопрос.

    Оценка и ответ записаны до первого куска (`read_grade`); вопрос уже засчитан
    (ответ из второй вкладки), нет открытого вопроса или его статьи больше нет
    в кодексе — ERR-MENTOR-003, и сотрудник проверки не видит.
    """
    providers = providers or MentorProviders()
    text = answer.strip()
    if not text:
        raise ValueError("check_quiz_answer: пустой ответ")
    answered_at = utc_now()
    article_number, question = await mentor.active_quiz_question(user_id)
    article = (await mentor.get_articles([article_number])).get(article_number)
    if article is None:
        raise AppError(
            code=mentor.ERR_MENTOR_NO_QUIZ_QUESTION,
            message="Training question refers to an article that is no longer in the codex",
            status_code=409,
        )
    request = check_request(article, question=question, answer=text)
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
        sources=[source_of(article, approval)],
        approved=approval.approves(article.chapter_number),
    )
