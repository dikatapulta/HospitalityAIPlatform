"""Тест Welcome-тренинга (spec 0118 §7): проверяет программа, без модели."""

from __future__ import annotations

import uuid

import pytest

from hospitality.modules.mentor.api import (
    ERR_MENTOR_WELCOME_UNAVAILABLE,
    WelcomeLearner,
    WelcomeTestRead,
    answer_welcome_question,
    is_welcome_due,
    open_welcome,
    set_welcome_newcomers_since,
    start_welcome_test,
    welcome_overview,
)
from hospitality.modules.mentor.tests.welcome_data import (
    COURSE,
    JOINED,
    newcomer,
    pass_steps,
    upload,
)
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Tenants = tuple[uuid.UUID, uuid.UUID]
RIGHT = (0, 1)  # верные варианты зала: «За 15 минут», «Две минуты»

pytestmark = pytest.mark.usefixtures("fake_file_storage")


async def _ready(text: str = COURSE) -> WelcomeLearner:
    await upload(text)
    learner = await newcomer("hall")
    await pass_steps(learner, ["hotel", "hall"])
    return learner


async def _refused(learner: WelcomeLearner, attempt_id: uuid.UUID, turn: int, choice: int) -> None:
    with pytest.raises(AppError) as raised:
        await answer_welcome_question(learner, attempt_id, turn=turn, choice=choice)
    assert (raised.value.code, raised.value.status_code) == (ERR_MENTOR_WELCOME_UNAVAILABLE, 409)


async def _answer_all(learner: WelcomeLearner, *choices: int) -> WelcomeTestRead:
    test = await start_welcome_test(learner, pass_percent=80)
    for turn, choice in enumerate(choices):
        test = (
            await answer_welcome_question(learner, test.attempt_id, turn=turn, choice=choice)
        ).test
    return test


async def test_wrong_answer_leads_to_its_step_and_retake_is_immediate(
    two_tenants: Tenants,
) -> None:
    with tenant_context(two_tenants[0]):
        learner = await _ready()
        await set_welcome_newcomers_since(JOINED)
        test = await start_welcome_test(learner, pass_percent=80)
        assert (test.turn, test.question_count) == (0, 2)
        assert test.question is not None
        assert test.question.options == ("За 15 минут", "Ровно к началу")
        assert "correct" not in test.model_dump_json()  # ответ наружу до выбора не уходит

        first = await answer_welcome_question(learner, test.attempt_id, turn=0, choice=0)
        assert (first.correct, first.explanation) == (True, "нужно переодеться.")
        second = await answer_welcome_question(learner, test.attempt_id, turn=1, choice=0)
        assert (second.correct, second.correct_option, second.step.key) == (False, 1, "hall")
        assert (second.test.percent, second.test.passed) == (50, False)
        assert [step.title for step in second.test.review_steps] == ["Зал"]
        assert await is_welcome_due(learner)

        passed = await _answer_all(learner, *RIGHT)
        assert (passed.attempt_id != test.attempt_id, passed.percent) == (True, 100)
        assert (passed.passed, passed.review_steps, passed.question) == (True, (), None)
        course = await open_welcome(learner)
        assert course.passed_at is not None and course.test.passed
        assert not await is_welcome_due(learner)
        # Сдал однажды — сдан, даже если попробовал ещё раз и ошибся.
        await _answer_all(learner, 1, 0)
        course = await open_welcome(learner)
        assert (course.test.passed, course.test.last_percent) == (True, 0)
        [summary] = await welcome_overview([learner])
        assert (summary.attempt_count, summary.test_passed) == (3, True)


async def test_lost_reply_is_repeated_and_a_changed_answer_is_not(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        learner, other = await _ready(), await newcomer("hall")
        test = await start_welcome_test(learner, pass_percent=80)
        reply = await answer_welcome_question(learner, test.attempt_id, turn=0, choice=1)
        again = await answer_welcome_question(learner, test.attempt_id, turn=0, choice=1)
        assert again == reply
        # Закрыл и вернулся — тот же вопрос той же попытки.
        resumed = await start_welcome_test(learner, pass_percent=50)
        assert (resumed.attempt_id, resumed.turn) == (test.attempt_id, 1)
        assert resumed.pass_percent == 80  # порог — снимок начала
        await _refused(learner, test.attempt_id, 0, 0)  # другой ответ на отвеченный
        await _refused(learner, test.attempt_id, 2, 0)  # вопрос впереди
        await _refused(learner, test.attempt_id, 1, 2)  # такого варианта нет
        await _refused(learner, test.attempt_id, -1, 0)
        await _refused(other, test.attempt_id, 1, 1)  # чужая попытка
        last = await answer_welcome_question(learner, test.attempt_id, turn=1, choice=1)
        assert last.test.percent == 50
        assert await answer_welcome_question(learner, test.attempt_id, turn=1, choice=1) == last


async def test_test_opens_after_own_steps_only(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        learner = await newcomer("hall")
        await pass_steps(learner, ["hotel"])
        with pytest.raises(AppError) as raised:
            await start_welcome_test(learner, pass_percent=80)
        assert raised.value.code == ERR_MENTOR_WELCOME_UNAVAILABLE
        assert (await pass_steps(learner, ["hall"])).test.open
        with pytest.raises(ValueError, match="порог"):
            await start_welcome_test(learner, pass_percent=0)


async def test_changed_questions_start_the_test_anew(two_tenants: Tenants) -> None:
    """Посреди попытки сменились вопросы — тест заново; сменился текст карточки — нет."""
    with tenant_context(two_tenants[0]):
        learner = await _ready()
        test = await start_welcome_test(learner, pass_percent=80)
        await answer_welcome_question(learner, test.attempt_id, turn=0, choice=0)
        await upload(COURSE.replace("Короткий текст.", "Новый текст."))
        assert (await start_welcome_test(learner, pass_percent=80)).turn == 1
        await upload(COURSE.replace("+ За 15 минут", "+ За 20 минут"))
        await _refused(learner, test.attempt_id, 1, 1)
        fresh = await start_welcome_test(learner, pass_percent=80)
        assert (fresh.attempt_id != test.attempt_id, fresh.turn) == (True, 0)
        [summary] = await welcome_overview([learner])
        assert summary.attempt_count == 0  # недоведённая попыткой не считается


async def test_percent_is_rounded_down(two_tenants: Tenants) -> None:
    """Два верных из трёх — 66 %, а не 67: порог 67 не взят."""
    third = "### Тест. Третий?\n+ да\n- нет\nПочему: так.\n## Шаг. Кухня"
    with tenant_context(two_tenants[0]):
        learner = await _ready(COURSE.replace("## Шаг. Кухня", third))
        test = await start_welcome_test(learner, pass_percent=67)
        for turn, choice in enumerate((0, 1, 1)):
            answer = await answer_welcome_question(
                learner, test.attempt_id, turn=turn, choice=choice
            )
        assert (answer.test.percent, answer.test.passed) == (66, False)
