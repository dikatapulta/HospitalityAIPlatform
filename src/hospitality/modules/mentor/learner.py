"""Язык занятия, который сотрудник выбрал сам (spec 0116 §5, миграция 0159; issue #1619).

Строки нет — русский: по имени и ответам язык не угадываем. Менеджер выбор не видит. Действует
ли выбор, решает вызывающий: у отеля включён флаг и есть хоть один проверенный перевод
(`translations.has_translated_articles`).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, UniqueConstraint, Uuid, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.mentor.models import LearnerLanguage, _string_enum
from hospitality.shared.db import Base, UTCDateTime, session_scope, utc_now
from hospitality.shared.tenancy import current_tenant_id


class MentorLearnerSettings(Base):
    """Выбор сотрудника: одна строка на отель и сотрудника, пока живёт учётка."""

    __tablename__ = "mentor_learner_settings"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", name="uq_mentor_learner_settings_tenant_id_user_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    language: Mapped[LearnerLanguage] = mapped_column(
        _string_enum(LearnerLanguage, "mentor_learner_language")
    )
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


async def learner_language(user_id: uuid.UUID) -> LearnerLanguage:
    """Что выбрал сотрудник; не выбирал — русский."""
    async with session_scope() as session:
        chosen = await session.scalar(
            select(MentorLearnerSettings.language).where(MentorLearnerSettings.user_id == user_id)
        )
    return chosen or LearnerLanguage.RU


async def set_learner_language(user_id: uuid.UUID, language: LearnerLanguage) -> None:
    """Запомнить выбор; повтор и смена — та же строка."""
    values = {"language": language, "updated_at": utc_now()}
    async with session_scope() as session:
        await session.execute(
            insert(MentorLearnerSettings)
            .values(id=uuid.uuid4(), user_id=user_id, **values)
            .on_conflict_do_update(
                constraint="uq_mentor_learner_settings_tenant_id_user_id", set_=values
            )
        )
