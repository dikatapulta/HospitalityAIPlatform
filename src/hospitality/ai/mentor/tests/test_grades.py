"""Разбор оценки в начале проверки (spec 0048 §5.5, spec 0116 §5): «Оценка: …» и «Баға: …».

По-казахски «неверно» — это «қате», но модель вправе написать «дұрыс емес»: «верно» из него
получиться не должно, где бы ни оборвался кусок потока.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal

import pytest

from hospitality.ai.gateway import api as gateway
from hospitality.ai.mentor.common import MentorDelta
from hospitality.ai.mentor.grades import (
    GRADE_LOOKAHEAD_CHARS,
    parse_grade,
    read_grade,
    verdict_language,
)
from hospitality.modules.mentor.api import LearnerLanguage, QuizGrade
from hospitality.shared.errors import AppError


@pytest.mark.parametrize(
    ("verdict", "grade"),
    [
        ("Оценка: верно\nВсё так.", QuizGrade.CORRECT),
        ("Оценка: частично верно\nНе хватило.", QuizGrade.PARTIAL),
        ("Оценка: неверно\nНет.", QuizGrade.WRONG),
        ("**Оценка:** Частично верно", QuizGrade.PARTIAL),
        ("Хороший ответ. Оценка: верно", None),
        ("", None),
        ("Баға: дұрыс\nБәрі солай.", QuizGrade.CORRECT),
        ("Баға: дұрыс", QuizGrade.CORRECT),
        ("Баға: дұрыс. Бәрі солай.", QuizGrade.CORRECT),
        ("**Баға: дұрыс**\nБәрі солай.", QuizGrade.CORRECT),
        ("Баға: жартылай дұрыс\nЖетіспеді.", QuizGrade.PARTIAL),
        ("**Баға:** Жартылай дұрыс.", QuizGrade.PARTIAL),
        ("Баға: қате\nЖоқ.", QuizGrade.WRONG),
        ("Баға: дұрыс емес\nЖоқ.", QuizGrade.WRONG),
        ("**Баға: дұрыс емес.**\nЖоқ.", QuizGrade.WRONG),
        # Строка продолжается — это не оценка: «неверный ответ», «не совсем верно», «верно, но».
        ("Баға: дұрыс жауап емес\nЖоқ.", None),
        ("Баға: жартылай дұрыс емес\nЖоқ.", None),
        ("Баға: дұрыс, бірақ толық емес\n", None),
        ("Баға: дұрысы — амандасу\n", None),
        ("Жақсы жауап. Баға: дұрыс", None),
    ],
)
def test_parse_grade(verdict: str, grade: QuizGrade | None) -> None:
    assert parse_grade(verdict) == grade


async def _stream(chunks: Sequence[str]) -> AsyncIterator[MentorDelta | gateway.LlmResponse]:
    for chunk in chunks:
        yield MentorDelta(text=chunk)
    yield gateway.LlmResponse(
        call_id=uuid.uuid4(),
        text="".join(chunks),
        model="mock",
        input_tokens=1,
        output_tokens=1,
        cost_usd=Decimal(0),
        latency_ms=1,
        prompt_hash="x",
    )


@pytest.mark.parametrize(
    ("chunks", "head", "grade"),
    [
        (["Оценка: ", "част", "ично верно", "\nНет."], "Оценка: частично верно", "partial"),
        # Обрыв на «Баға: ж…» — ещё не оценка; «дұрыс» — тоже, пока строка не кончилась.
        (["Баға: ж", "артылай д", "ұрыс", "\nЖоқ."], "Баға: жартылай дұрыс\nЖоқ.", "partial"),
        (["Баға: дұрыс", " емес", "\nЖоқ."], "Баға: дұрыс емес\nЖоқ.", "wrong"),
        (["Баға: дұрыс", "\nБәрі", " солай."], "Баға: дұрыс\nБәрі", "correct"),
        (["Баға: қ", "ате", ".", " Жоқ."], "Баға: қате.", "wrong"),
    ],
)
async def test_grade_waits_for_the_end_of_the_kazakh_line(
    chunks: list[str], head: str, grade: str
) -> None:
    replies = _stream(chunks)
    text, parsed, response = await read_grade(replies, flow="quiz_check")
    assert (text, parsed and parsed.value, response) == (head, grade, None)


@pytest.mark.parametrize(
    ("chunks", "grade"),
    [
        (["Баға: ж"], None),  # поток кончился посреди слова — оценки нет, и «верно» тоже
        (["Баға: ", "дұрыс"], QuizGrade.CORRECT),  # весь ответ — одна строка
        (["Баға: дұрыс", " емес"], QuizGrade.WRONG),
    ],
)
async def test_whole_answer_shorter_than_a_line(chunks: list[str], grade: QuizGrade | None) -> None:
    text, parsed, response = await read_grade(_stream(chunks), flow="quiz_check")
    assert (text, parsed) == ("".join(chunks), grade)
    assert response is not None


async def test_answer_without_a_grade_is_not_held_forever() -> None:
    chunks = ["Баға: дұрыс жауап емес, өйткені ", "қонақпен алдымен амандасу керек еді", " — бап."]
    text, grade, response = await read_grade(_stream(chunks), flow="quiz_check")
    assert grade is None and response is None
    assert GRADE_LOOKAHEAD_CHARS <= len(text) < len("".join(chunks))


async def test_empty_answer_is_an_error_before_anything_is_recorded() -> None:
    with pytest.raises(AppError):
        await read_grade(_stream([""]), flow="quiz_check")


def test_language_of_a_stored_verdict() -> None:
    assert verdict_language("**Баға: қате**\nЖоқ.") is LearnerLanguage.KK
    assert verdict_language("Оценка: неверно\n«Баға» — нет.") is LearnerLanguage.RU
    assert verdict_language("Не хватило приветствия.") is LearnerLanguage.RU
    # Модель пропустила строку оценки: казахский текст русскому голосу не отдаём.
    assert verdict_language("Алдымен амандасу керек еді.") is LearnerLanguage.KK
    assert verdict_language("Оценка: верно\nПо-казахски это «қонақ».") is LearnerLanguage.RU
