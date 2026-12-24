"""ORM-модели хвостов передачи смены (spec 0103 §3, §5, #1562).

Хвост — открытая позиция номера, а не строка смены: живёт от записи до закрытия с исходом
и по сменам не копируется. Таблицы тенантные, канон RLS `TenantIsolationCanary`; RLS-блок
и триггеры — миграция 0140.

- `shift_tails` — хвост: номер, вид, сумма и валюта (могут быть пустыми), суть шифртекстом,
  исход (`NULL` — открыт), `stay_id` — у отеля с чтением Opera, `guest_left_at` — выезд.
- `shift_tail_events` — история, только вставка (триггер): правится лишь стирание текста.
- `handover_tail_lines` — снимок хвостов в редакции кассы при фиксации, без текста — его хэш;
  строки не меняются, вставка — только в незамороженную редакцию (триггер).

`stay_id` — без FK: граница модулей (как у `room_service_orders`), Stay удаляет ретеншн guests,
ссылку обнуляет ретеншн текста хвостов (`tail_retention.py`). Текст — шифртекст канона
`platform/field_encryption.py`: суть о госте (PII_REGISTRY); в журнал, логи и модель не идёт.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.shift_handover.models import MONEY, _string_enum, _tenant_column
from hospitality.shared.db import Base, UTCDateTime, utc_now

MAX_ROOMS_CHARS: Final = 24
MAX_TAIL_TEXT_CHARS: Final = 120
MAX_TAIL_NOTE_CHARS: Final = 300
MAX_EVENT_VALUE_CHARS: Final = 40


class TailKind(enum.StrEnum):
    """Вид хвоста (§5) — перечень в коде, порядок — как в списке выбора."""

    PAY_LATER = "pay_later"
    DEPOSIT = "deposit"
    VALUABLES = "valuables"
    FINE = "fine"
    LATE_CHECKOUT = "late_checkout"
    TRANSFER_UNPAID = "transfer_unpaid"
    PAYMENT_FAILING = "payment_failing"
    OTHER = "other"


class TailOutcome(enum.StrEnum):
    """Исход закрытия (§5): кто и с каким подтверждением — `tail_close.py`."""

    PAID = "paid"
    RETURNED = "returned"
    WRITTEN_OFF = "written_off"
    MISTAKE = "mistake"


class TailEventKind(enum.StrEnum):
    """Строка истории хвоста (§3)."""

    OPENED = "opened"
    CHANGED = "changed"
    NOTE = "note"
    CLOSED = "closed"
    REOPENED = "reopened"
    TEXT_ERASED = "text_erased"


class ShiftTail(Base):
    """Хвост номера; открыт, пока `outcome` пуст."""

    __tablename__ = "shift_tails"
    __table_args__ = (
        CheckConstraint("(amount IS NULL) = (currency IS NULL)", name="amount_has_currency"),
        CheckConstraint("(outcome IS NULL) = (closed_at IS NULL)", name="closed_has_outcome"),
        CheckConstraint("amount IS NULL OR amount > 0", name="amount_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = _tenant_column()
    rooms: Mapped[str] = mapped_column(String(MAX_ROOMS_CHARS))
    stay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), index=True)
    kind: Mapped[TailKind] = mapped_column(_string_enum(TailKind, "shift_tail_kind"))
    amount: Mapped[Decimal | None] = mapped_column(MONEY)
    currency: Mapped[str | None] = mapped_column(String(3))
    # Сумма была хоть раз: «Внесено по ошибке» у такого хвоста — по правилам «Списано» (§5).
    had_amount: Mapped[bool] = mapped_column(Boolean(), default=False)
    text_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    text_erased_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    outcome: Mapped[TailOutcome | None] = mapped_column(
        _string_enum(TailOutcome, "shift_tail_outcome")
    )
    guest_left_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    closed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class ShiftTailEvent(Base):
    """Строка истории: «было → стало» поля (суть — шифртекстом), примечание, закрытие с
    исходом и доказательством подтверждения, открытие заново, стирание текста."""

    __tablename__ = "shift_tail_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = _tenant_column()
    tail_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("shift_tails.id", ondelete="CASCADE"), index=True
    )
    event: Mapped[TailEventKind] = mapped_column(_string_enum(TailEventKind, "shift_tail_event"))
    field: Mapped[str | None] = mapped_column(String(16))
    value_before: Mapped[str | None] = mapped_column(String(MAX_EVENT_VALUE_CHARS))
    value_after: Mapped[str | None] = mapped_column(String(MAX_EVENT_VALUE_CHARS))
    # Примечание или «было → стало» сути: JSON шифртекстом; стирается по сроку текста.
    text_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    outcome: Mapped[TailOutcome | None] = mapped_column(
        _string_enum(TailOutcome, "shift_tail_event_outcome")
    )
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    actor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class HandoverTailLine(Base):
    """Хвост в замороженной редакции кассы (§5, «Передача»): id, номер, вид, сумма, валюта,
    исход (`NULL` — открыт) и хэш текста; самого текста нет."""

    __tablename__ = "handover_tail_lines"
    __table_args__ = (
        UniqueConstraint("revision_id", "tail_id", name="uq_handover_tail_lines_revision_tail"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = _tenant_column()
    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("handover_revisions.id", ondelete="CASCADE"), index=True
    )
    tail_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    rooms: Mapped[str] = mapped_column(String(MAX_ROOMS_CHARS))
    kind: Mapped[TailKind] = mapped_column(_string_enum(TailKind, "handover_tail_line_kind"))
    amount: Mapped[Decimal | None] = mapped_column(MONEY)
    currency: Mapped[str | None] = mapped_column(String(3))
    outcome: Mapped[TailOutcome | None] = mapped_column(
        _string_enum(TailOutcome, "handover_tail_line_outcome")
    )
    text_sha256: Mapped[str | None] = mapped_column(String(64))
