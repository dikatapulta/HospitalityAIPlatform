"""Схемы «Урока дня» (spec 0114): состав дня, открытый вопрос, назначение и сводка менеджеру."""

from __future__ import annotations

import uuid
from datetime import date

from pydantic import BaseModel, ConfigDict

from hospitality.modules.mentor.models import LearnerLanguage, QuizGrade
from hospitality.modules.mentor.schemas import CodexArticleRead, ExamAssignmentRead


class LessonEntry(BaseModel):
    """Статья в составе «Урока дня» (spec 0114 §10): так она лежит в `mentor_lesson_days`.

    `answered` без оценки — проверку модели не разобрать: день она закрывает, а статья придёт
    завтра. Отпечаток — чтобы ошибку прошлых дней не приписать другой статье с тем же номером.
    """

    model_config = ConfigDict(frozen=True)

    number: str
    digest: str
    answered: bool = False
    grade: QuizGrade | None = None


class LessonArticleRead(LessonEntry):
    """Статья урока для экрана: `rule_first` — правило показывают до вопроса (§4)."""

    rule_first: bool


class LessonRead(BaseModel):
    """Урок сотрудника на день (spec 0114 §4).

    `assigned` ложно — учить нечему: службе урок не назначен или назначенные главы не
    утверждены. Назначено, а статей нет — всё повторено, сегодня урока нет.
    """

    model_config = ConfigDict(frozen=True)

    lesson_on: date
    assigned: bool
    articles: list[LessonArticleRead]

    @property
    def current(self) -> LessonArticleRead | None:
        """Статья, на которой сотрудник остановился; `None` — урок пройден или пуст."""
        return next((article for article in self.articles if not article.answered), None)

    @property
    def completed(self) -> bool:
        return bool(self.articles) and self.current is None


class LessonQuestion(BaseModel):
    """Открытый вопрос урока: статья, о которой спросили, язык вопроса и день, которому
    зачтётся ответ."""

    model_config = ConfigDict(frozen=True)

    lesson_on: date
    article: CodexArticleRead
    question: str
    language: LearnerLanguage = LearnerLanguage.RU


class LessonAnswered(BaseModel):
    """Зачтённый ответ: урок после него и диалог, в который ляжет проверка."""

    model_config = ConfigDict(frozen=True)

    lesson: LessonRead
    conversation_id: uuid.UUID


class LessonAssignmentRead(ExamAssignmentRead):
    """Назначенный урок (spec 0114 §3): те же поля, что у экзамена, но глава — хотя бы одна."""


class ReturningArticle(BaseModel):
    """Статья из «Чаще всего возвращаются» (§9) — номером и названием нынешнего кодекса."""

    model_config = ConfigDict(frozen=True)

    number: str
    title: str


class LessonNumbers(BaseModel):
    """Числа сводки за неделю (§9) — только общие, ни одной строки о человеке."""

    model_config = ConfigDict(frozen=True)

    passed: int
    learned_average: int
    returning: list[ReturningArticle]


class LessonSummary(BaseModel):
    """Сводка назначения менеджеру (§9).

    `articles` — скольким статьям оно учит сейчас: ноль — ни одна глава не утверждена.
    `numbers` пусто — сотрудников меньше `LESSON_SUMMARY_MIN_PEOPLE`, и общее число выдало бы
    человека.
    """

    model_config = ConfigDict(frozen=True)

    members: int
    articles: int
    numbers: LessonNumbers | None
