"""Ход «Урока дня» (spec 0114 §6): правило из кодекса, вопрос и проверка промптами «Тренировки»."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import date, timedelta

import pytest
from prometheus_client import REGISTRY

from hospitality.ai.gateway.api import MockLlmProvider
from hospitality.ai.mentor.codex_upload import upload_codex
from hospitality.ai.mentor.common import MentorDelta, MentorDone, MentorEvent, MentorProviders
from hospitality.ai.mentor.lesson import (
    LessonDone,
    LessonStep,
    check_lesson_answer,
    next_lesson_question,
)
from hospitality.ai.mentor.quiz import CHECK_PROMPT, QUESTION_PROMPT
from hospitality.ai.mentor.tests.conftest import LONG, codex_files, providers
from hospitality.ai.prompts import load_prompt
from hospitality.modules.mentor import api as mentor
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

pytestmark = pytest.mark.usefixtures("mentor_enabled")

DAY = date(2026, 12, 25)
QUESTION = "Гость подходит, пока вы говорите по телефону. Что вы сделаете?"
LESSON_CODEX = f"""Название: Кодекс отеля «Тест»
# Служба приёма
## Раздел 1. Стойка
### Глава 1. Администратор
#### Статья 1. Встреча гостя у стойки
1. {LONG}
Источник: стандарт службы приёма.
#### Статья 2. Жалоба гостя
1. Жалоба. {LONG}
Источник: стандарт службы приёма.
"""


async def _prepare() -> None:
    await upload_codex(codex_files(LESSON_CODEX), uploaded_by_user_id=None, providers=providers())
    await mentor.create_lesson_assignment(
        chapter_numbers=[1], service_keys=[], created_by_user_id=None
    )


def _ask(
    user_id: uuid.UUID, fakes: MentorProviders, day: date = DAY
) -> AsyncGenerator[MentorEvent, None]:
    return next_lesson_question(user_id, service_keys=[], today=day, providers=fakes)


async def _all(events: AsyncGenerator[MentorEvent, None]) -> list[MentorEvent]:
    return [event async for event in events]


async def _answer(user_id: uuid.UUID, verdict: str) -> LessonDone:
    *_, done = await _all(
        check_lesson_answer(user_id, "Поздороваюсь.", providers=providers(answer=verdict))
    )
    assert isinstance(done, LessonDone)
    return done


async def test_rule_question_and_check(hotel: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Сначала `step` с текстом статьи, затем вопрос; в проверке — статья, а в «Где ошибаются»
    и в «Тренировке» урока нет."""
    tenant_id, user_id = hotel
    with tenant_context(tenant_id):
        await _prepare()
        asking = providers(answer=QUESTION)
        step, *deltas, done = await _all(_ask(user_id, asking))
        assert isinstance(step, LessonStep) and step.rule is not None
        assert (step.number, step.total) == (1, 2)
        assert (step.article_number, step.article_title) == ("1", "Встреча гостя у стойки")
        [article] = (await mentor.get_articles(["1"])).values()
        assert (step.rule.text, step.rule.source) == (article.body, article.source)
        assert deltas and all(isinstance(event, MentorDelta) for event in deltas)
        assert isinstance(done, MentorDone) and (done.answer, done.sources) == (QUESTION, [])
        assert isinstance(asking.streaming, MockLlmProvider)
        [request] = asking.streaming.calls
        assert (request.purpose, request.system) == ("mentor", load_prompt(QUESTION_PROMPT).strip())

        checking = providers(answer="Оценка: неверно\nКак правильно [Статья 1].")
        *_, checked = await _all(check_lesson_answer(user_id, " Промолчу. ", providers=checking))
        assert isinstance(checked, LessonDone)
        assert (checked.completed, checked.graded) == (False, True)
        assert [source.number for source in checked.sources] == ["1"]
        assert isinstance(checking.streaming, MockLlmProvider)
        [request] = checking.streaming.calls
        assert request.system == load_prompt(CHECK_PROMPT).strip()
        payload = json.loads(request.messages[0].content)
        assert (payload["вопрос"], payload["ответ_сотрудника"]) == (QUESTION, "Промолчу.")

        assert await mentor.quiz_stats_by_user(user_ids=[user_id]) == []
        assert await mentor.get_conversation(user_id, mentor.ConversationMode.QUIZ) is None
        dialog = await mentor.get_conversation(user_id, mentor.ConversationMode.LESSON)
        assert dialog is not None
        assert [m.text for m in dialog.messages] == [QUESTION, "Промолчу.", checked.answer]

        second, *_ = await _all(_ask(user_id, providers(answer=QUESTION)))
        assert isinstance(second, LessonStep)
        assert (second.number, second.article_number) == (2, "2")
        assert (await _answer(user_id, "Оценка: верно\nВсё так.")).completed


async def test_known_rule_comes_only_in_the_verdict(hotel: tuple[uuid.UUID, uuid.UUID]) -> None:
    """После верного ответа статья возвращается вопросом без правила (§4)."""
    tenant_id, user_id = hotel
    with tenant_context(tenant_id):
        await _prepare()
        for _ in range(2):
            await _all(_ask(user_id, providers(answer=QUESTION)))
            await _answer(user_id, "Оценка: верно\nВсё так.")
        step, *_ = await _all(_ask(user_id, providers(answer=QUESTION), DAY + timedelta(days=1)))
        assert isinstance(step, LessonStep) and step.rule is None


async def test_ungraded_answer_is_told_and_counted_for_the_alert(
    hotel: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_id, user_id = hotel
    with tenant_context(tenant_id):
        await _prepare()
        await _all(_ask(user_id, providers(answer=QUESTION)))
        done = await _answer(user_id, "Хорошо, но мало.")
        assert (done.graded, done.completed) == (False, False)
    labels = {"tenant_id": str(tenant_id), "flow": "lesson_check", "reason": "ungraded"}
    assert REGISTRY.get_sample_value("mentor_turn_failures_total", labels) == 1


async def test_grade_is_kept_when_the_employee_leaves(
    hotel: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Увидел «Оценка: неверно» и ушёл (#966): ответ зачтён, вопрос снят, проверка не записана."""
    tenant_id, user_id = hotel
    with tenant_context(tenant_id):
        await _prepare()
        await _all(_ask(user_id, providers(answer=QUESTION)))
        verdict = "Оценка: неверно\nКак правильно: сначала поздороваться [Статья 1]."
        checking = check_lesson_answer(user_id, "Промолчу.", providers=providers(answer=verdict))
        first = await anext(checking)
        await checking.aclose()
        assert isinstance(first, MentorDelta) and first.text == "Оценка: неверно\n"
        lesson = await mentor.open_lesson(user_id, service_keys=[], today=DAY)
        assert [article.grade for article in lesson.articles] == [mentor.QuizGrade.WRONG, None]
        dialog = await mentor.get_conversation(user_id, mentor.ConversationMode.LESSON)
        assert dialog is not None and [m.text for m in dialog.messages] == [QUESTION, "Промолчу."]


async def test_no_question_and_finished_lesson_cost_nothing(
    hotel: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Ответа без вопроса и вопроса в пройденном уроке модель не видит — ERR-MENTOR-003."""
    tenant_id, user_id = hotel
    fakes = providers()
    with tenant_context(tenant_id):
        await _prepare()
        with pytest.raises(AppError) as unasked:
            await _all(check_lesson_answer(user_id, "Ответ", providers=fakes))
        for _ in range(2):
            await _all(_ask(user_id, providers(answer=QUESTION)))
            await _answer(user_id, "Оценка: верно\nВсё так.")
        with pytest.raises(AppError) as finished:
            await _all(_ask(user_id, fakes))
    assert unasked.value.code == finished.value.code == mentor.ERR_MENTOR_NO_QUIZ_QUESTION
    assert isinstance(fakes.streaming, MockLlmProvider) and fakes.streaming.calls == []


async def test_answer_after_midnight_belongs_to_the_asked_lesson(
    hotel: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Ночная смена: «сегодня» проверка не спрашивает — день берётся из вопроса."""
    tenant_id, user_id = hotel
    with tenant_context(tenant_id):
        await _prepare()
        await _all(_ask(user_id, providers(answer=QUESTION)))
        await _answer(user_id, "Оценка: верно\nВсё так.")
        lesson = await mentor.open_lesson(user_id, service_keys=[], today=DAY)
        assert [article.answered for article in lesson.articles] == [True, False]
        tomorrow = await mentor.open_lesson(user_id, service_keys=[], today=DAY + timedelta(days=1))
        assert [a.number for a in tomorrow.articles] == ["1", "2"]
        assert not any(article.answered for article in tomorrow.articles)
