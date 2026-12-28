"""ORM-модели Welcome-тренинга (spec 0118, миграция 0160) — тенантные, RLS-канон 0002.

Курс один на отель и лежит целиком (`document` — `welcome_course.WelcomeCourse`); фото и люди —
строками, потому что меняются без новой загрузки. Прогресс держится за ключи шагов и дел, а не
за строки курса: новая редакция его не трогает (§6).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class MentorWelcomeCourse(Base):
    """Курс отеля; `edition` растёт с каждой загрузкой — по ней видна гонка двух загрузок."""

    __tablename__ = "mentor_welcome_courses"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), unique=True, default=current_tenant_id
    )
    edition: Mapped[int] = mapped_column(Integer())
    document: Mapped[dict[str, Any]] = mapped_column(JSONB())
    # «Показывать новым с …» (§5): членство не раньше этого момента — новичок. NULL — никому сам.
    show_to_joined_since: Mapped[datetime | None] = mapped_column(UTCDateTime())
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MentorWelcomeImage(Base):
    """Фото карточки или места: имя из курса → файл узла `platform/files.py`."""

    __tablename__ = "mentor_welcome_images"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_mentor_welcome_images_tenant_id_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    name: Mapped[str] = mapped_column(String(255))
    # Сумма присланного файла, а не хранимого WebP: то же фото повторно не кодируется.
    source_sha256: Mapped[str] = mapped_column(String(64))
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("uploaded_files.id", ondelete="CASCADE"), index=True
    )


class MentorWelcomePerson(Base):
    """Кто стоит на месте карточки «Люди» (§9). Имени нет — должность без человека.

    `edited_at` — имя или фото меняли в кабинете: следующая загрузка их не трогает.
    """

    __tablename__ = "mentor_welcome_people"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "step_key",
            "position",
            name="uq_mentor_welcome_people_tenant_id_step_key_position",
        ),
        CheckConstraint("full_name IS NOT NULL OR photo_file_id IS NULL", name="photo_has_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    step_key: Mapped[str] = mapped_column(String(40))
    position: Mapped[str] = mapped_column(String(120))
    full_name: Mapped[str | None] = mapped_column(String(120))
    # Файл удалён узлом — человек остаётся без фото (SET NULL).
    photo_file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("uploaded_files.id", ondelete="SET NULL"), index=True
    )
    photo_source_sha256: Mapped[str | None] = mapped_column(String(64))
    edited_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MentorWelcomeLearner(Base):
    """Сотрудник и курс: кому показывать, дорожки, начат, пройден (§4–5)."""

    __tablename__ = "mentor_welcome_learners"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", name="uq_mentor_welcome_learners_tenant_id_user_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Решение менеджера: назначен или снят; NULL — решает дата `show_to_joined_since`.
    assigned: Mapped[bool | None] = mapped_column(Boolean())
    # Выбранные дорожки; NULL — не выбирали, пустой список — «ни одной».
    tracks: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    passed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MentorWelcomeStep(Base):
    """Шаг курса у сотрудника: где остановился и какой текст прочитал (§6)."""

    __tablename__ = "mentor_welcome_steps"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "step_key",
            name="uq_mentor_welcome_steps_tenant_id_user_id_step_key",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    step_key: Mapped[str] = mapped_column(String(40))
    card: Mapped[int] = mapped_column(Integer())  # номер карточки с нуля
    step_digest: Mapped[str] = mapped_column(String(64))
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MentorWelcomeAttempt(Base):
    """Попытка теста (§7): выбранные варианты по порядку вопросов, порог — снимок начала."""

    __tablename__ = "mentor_welcome_attempts"
    __table_args__ = (
        CheckConstraint(
            "(finished_at IS NULL) = (percent IS NULL)"
            " AND (finished_at IS NULL) = (passed IS NULL)",
            name="result_only_when_finished",
        ),
        # Идущая попытка у сотрудника одна: «Начать» из двух вкладок — та же попытка.
        Index(
            "uq_mentor_welcome_attempts_open",
            "tenant_id",
            "user_id",
            unique=True,
            postgresql_where="finished_at IS NULL",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    questions_digest: Mapped[str] = mapped_column(String(64))
    pass_percent: Mapped[int] = mapped_column(Integer())
    choices: Mapped[list[int]] = mapped_column(JSONB())
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    percent: Mapped[int | None] = mapped_column(Integer())
    passed: Mapped[bool | None] = mapped_column(Boolean())


class MentorWelcomeTask(Base):
    """Дело первой недели у сотрудника (§7): строка есть, пока дело отмечено."""

    __tablename__ = "mentor_welcome_tasks"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "task_key",
            name="uq_mentor_welcome_tasks_tenant_id_user_id_task_key",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    task_key: Mapped[str] = mapped_column(String(40))
    done_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
