"""Расписание «Урока дня» (spec 0114 §4) — чистые правила, без БД.

Оценка ответа двигает статью по шагам (`after_answer`), состав дня собирают просроченные,
сегодняшние и новые статьи (`compose_lesson`). Дни — местные даты отеля: их выбирает
вызывающий, часов здесь нет.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Final, NamedTuple

from hospitality.modules.mentor.lesson_models import LessonStep
from hospitality.modules.mentor.models import QuizGrade

LESSON_SIZE: Final = 3
# Новое правило сотрудник читает целиком — больше двух за день не дают.
LESSON_NEW_MAX: Final = 2

_AGAIN_AFTER: Final = timedelta(days=1)
_MISTAKE_AFTER: Final = timedelta(days=2)
_CONTROL_AFTER: Final = timedelta(days=28)
# Столько верных подряд отправляют статью на проверку через `_CONTROL_AFTER`.
_CONTROL_STREAK: Final = 2


class Progress(NamedTuple):
    """Где статья в расписании сотрудника; `due_on` пуст только у ушедшей из урока."""

    step: LessonStep
    correct_streak: int
    due_on: date | None

    @property
    def rule_first(self) -> bool:
        """Правило звучит до вопроса: статья новая или в прошлый раз ответили с ошибкой."""
        return self.step is LessonStep.NEW or (
            self.step is LessonStep.LEARNING and self.correct_streak == 0
        )


def article_digest(title: str, body: str, source: str) -> str:
    """Отпечаток статьи (§5): SHA-256 названия, текста и источника."""
    return hashlib.sha256(
        json.dumps([title, body, source], ensure_ascii=False).encode()
    ).hexdigest()


def after_answer(progress: Progress, grade: QuizGrade | None, *, on: date) -> Progress:
    """Куда статья уходит после ответа в урок дня `on` — таблица §4.

    `grade=None` — оценку модели не разобрать: шаг тот же, статья остаётся на завтра.
    """
    if grade is None:
        return progress._replace(due_on=on + _AGAIN_AFTER)
    if grade is not QuizGrade.CORRECT:
        return Progress(LessonStep.LEARNING, 0, on + _MISTAKE_AFTER)
    streak = progress.correct_streak + 1
    if progress.step is LessonStep.CONTROL:
        return Progress(LessonStep.RETIRED, streak, None)
    if streak >= _CONTROL_STREAK:
        return Progress(LessonStep.CONTROL, streak, on + _CONTROL_AFTER)
    return Progress(LessonStep.LEARNING, streak, on + _AGAIN_AFTER)


def compose_lesson(pool: Sequence[str], progress: Mapping[str, Progress], *, on: date) -> list[str]:
    """Статьи урока дня `on` (§4) из пула сотрудника `pool` — номеров по порядку кодекса.

    Сначала просроченные и сегодняшние (раньше `due_on` — раньше), потом те, что сотруднику
    ещё не встречались. Переписанная в новой редакции (`new` с датой, §5) идёт по своей дате,
    но в `LESSON_NEW_MAX` новых считается тоже: её правило читают заново.
    """
    due: list[tuple[date, str]] = []
    unseen: list[str] = []
    for number in pool:
        known = progress.get(number)
        if known is None:
            unseen.append(number)
        elif known.due_on is not None and known.due_on <= on:
            due.append((known.due_on, number))
    due.sort(key=lambda item: item[0])  # сортировка устойчива: при равной дате — порядок кодекса
    lesson: list[str] = []
    new = 0
    for number in [number for _, number in due] + unseen:
        if len(lesson) == LESSON_SIZE:
            break
        if number not in progress or progress[number].step is LessonStep.NEW:
            if new == LESSON_NEW_MAX:
                continue
            new += 1
        lesson.append(number)
    return lesson
