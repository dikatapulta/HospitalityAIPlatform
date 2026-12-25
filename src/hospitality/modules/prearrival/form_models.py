"""Таблицы анкеты до заезда (spec 0104 §4, миграция 0151) — тенантные, RLS-канон 0002.

Ответы гостя — один шифртекст, и есть он ровно у состояния `submitted` (CHECK в базе):
закрыть анкету и оставить данные нельзя. Квитанция — только вставка (триггер): что стало
с анкетой, почему и кто; ответов в ней нет. Обе уходят каскадом с приглашением.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Integer, LargeBinary, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.prearrival.models import _enum_column
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class PreRegistrationState(enum.StrEnum):
    """Состояние анкеты; ответы есть только у `submitted`."""

    SUBMITTED = "submitted"
    # «Сверено с документом и внесено в Opera».
    TRANSFERRED = "transferred"
    # «Не совпадает с документом — удалить».
    DISCARDED = "discarded"
    # Срок вышел: почему — в квитанции.
    EXPIRED = "expired"


class PreRegistrationOutcome(enum.StrEnum):
    """Чем кончилась анкета — исход квитанции."""

    TRANSFERRED = "transferred"
    DISCARDED = "discarded"
    EXPIRED = "expired"


class FormExpiry(enum.StrEnum):
    """Какое из событий без человека стёрло ответы (§4, «Стирание»)."""

    BOOKING_GONE = "booking_gone"
    DAY_PASSED = "day_passed"
    STAY_ATTACHED = "stay_attached"


class PreRegistration(Base):
    """Анкета до заезда (GLOSSARY) — строка на приглашение; повторная отправка её заменяет.

    `content_sha256` — хэш содержимого вместе с солью из него же: предмет подтверждения
    «Сверено и внесено». Соль уходит со стёртым шифртекстом, и по хэшу ответы не подобрать.
    """

    __tablename__ = "pre_registrations"
    __table_args__ = (
        CheckConstraint(
            "(state = 'submitted') = (payload_ciphertext IS NOT NULL)",
            name="only_submitted_has_answers",
        ),
    )

    invite_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("arrival_invites.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    state: Mapped[PreRegistrationState] = mapped_column(
        _enum_column(PreRegistrationState, "pre_registration_state")
    )
    payload_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    content_sha256: Mapped[str] = mapped_column(String(64))
    submissions: Mapped[int] = mapped_column(Integer())
    consent_version: Mapped[str] = mapped_column(String(16))
    submitted_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # «Просмотрено» ресепшена у анкеты без данных документа; новая отправка снимает (§5).
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class PreRegistrationReceipt(Base):
    """Квитанция анкеты — только вставка: исход, причина или сотрудник, хэш содержимого."""

    __tablename__ = "pre_registration_receipts"
    __table_args__ = (
        CheckConstraint(
            "(outcome = 'expired') = (expired_because IS NOT NULL)"
            " AND (outcome = 'expired') = (actor_user_id IS NULL)",
            name="staff_or_expiry",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    invite_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("arrival_invites.id", ondelete="CASCADE"), index=True
    )
    outcome: Mapped[PreRegistrationOutcome] = mapped_column(
        _enum_column(PreRegistrationOutcome, "pre_registration_outcome")
    )
    expired_because: Mapped[FormExpiry | None] = mapped_column(
        _enum_column(FormExpiry, "pre_registration_expiry")
    )
    content_sha256: Mapped[str] = mapped_column(String(64))
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # `ConfirmationProof` (`platform/staff_confirm`) шифртекстом — канон подписей 0147.
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
