"""ORM-модели «Урока дня» (spec 0114 §10, миграция 0150) — тенантные, RLS-канон 0002.

Назначение решает, чему учить, повторение помнит, когда статья вернётся к сотруднику, день
держит состав урока. Отметка глав «номер + название» — та же, что у назначенного экзамена.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.mentor.models import LearnerLanguage, QuizGrade, _string_enum
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class LessonStep(enum.StrEnum):
    """Шаг повторения статьи (spec 0114 §4); переходы — `lesson_schedule.after_answer`."""

    NEW = "new"
    LEARNING = "learning"
    CONTROL = "control"
    RETIRED = "retired"


class MentorLessonAssignment(Base):
    """Назначение урока (spec 0114 §3) — копия `MentorExamAssignment`: главы и кому.

    Главы — снимок `{number, title}`, хотя бы одна: в отличие от экзамена пустой список
    «всем кодексом» не значит. Не правится: «Снять» ставит `archived_at`.
    """

    __tablename__ = "mentor_lesson_assignments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    chapters: Mapped[list[dict[str, int | str]]] = mapped_column(JSONB())
    service_keys: Mapped[list[str]] = mapped_column(JSONB())
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    archived_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MentorLessonItem(Base):
    """Повторение одной статьи одним сотрудником (spec 0114 §4).

    Строка появляется с первым ответом: статья без строки сотруднику ещё не встречалась.
    """

    __tablename__ = "mentor_lesson_items"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "article_number",
            name="uq_mentor_lesson_items_tenant_id_user_id_article_number",
        ),
        CheckConstraint("(step = 'retired') = (due_on IS NULL)", name="only_retired_is_not_due"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Номер статьи нынешнего кодекса, язык последнего показа и отпечаток показанного: русский
    # текст (`article_digest`) или пара текстов (`pair_digest`, spec 0116 §6). Загрузка новой
    # редакции сверяет их той же транзакцией (`lesson_upkeep.sync_lessons`, §5).
    article_number: Mapped[str] = mapped_column(String(16))
    language: Mapped[LearnerLanguage] = mapped_column(
        _string_enum(LearnerLanguage, "mentor_learner_language"),
        default=LearnerLanguage.RU,
        server_default=LearnerLanguage.RU.value,
    )
    article_digest: Mapped[str] = mapped_column(String(64))
    step: Mapped[LessonStep] = mapped_column(_string_enum(LessonStep, "mentor_lesson_step"))
    correct_streak: Mapped[int] = mapped_column(Integer())
    # Самый ранний день следующего показа, местная дата отеля; пусто — статья ушла из урока.
    due_on: Mapped[date | None] = mapped_column(Date())
    last_grade: Mapped[QuizGrade | None] = mapped_column(
        _string_enum(QuizGrade, "mentor_quiz_grade")
    )
    last_shown_on: Mapped[date] = mapped_column(Date())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class MentorLessonDay(Base):
    """Урок сотрудника на день: состав и оценки (spec 0114 §4), 30 дней."""

    __tablename__ = "mentor_lesson_days"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "lesson_on",
            name="uq_mentor_lesson_days_tenant_id_user_id_lesson_on",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    lesson_on: Mapped[date] = mapped_column(Date())  # местная дата отеля
    # Массив `LessonEntry` по порядку показа.
    articles: Mapped[list[dict[str, str | bool | None]]] = mapped_column(JSONB())
