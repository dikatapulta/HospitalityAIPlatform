"""ORM-модели журналов табеля: исправления дня и месяцы (spec 0096 §4, §6; #1477).

Обе таблицы — только вставка: функции правки или удаления строки нет ни у модуля, ни у кабинета;
удаляет их только ретеншн месяцем целиком (spec 0096 §8). Действует последняя строка: у дня —
исправления после последнего «Вернуть расчёт по отметкам» (`journal.py`), у месяца — последняя
строка месяца (нет строк — месяц открыт). Свободный текст ведущего — комментарий исправления
и причина повторного открытия — шифртекстом (`platform/field_encryption.py`): в нём бывают
имена и подробности о здоровье. Доказательство подтверждения закрытия — тоже шифртекстом,
как у архива записок. Канон RLS — `TenantIsolationCanary`, миграция 0110.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import Date, Enum, ForeignKey, Index, LargeBinary, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.platform.timesheet_config import MAX_REASON_CHARS
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class CorrectionKind(enum.StrEnum):
    """Вид исправления дня (§4): что ведущий табель решил вместо расчёта по отметкам."""

    TIME = "time"  # «Время прихода и ухода»
    ABSENCE = "absence"  # «Причина отсутствия» — код дня на даты «с»–«по»
    OVERTIME = "overtime"  # «Признать сверхурочные»
    AS_SCHEDULED = "as_scheduled"  # «Считать по графику»
    SHIFT = "shift"  # «Другая смена в этот день»
    RESET = "reset"  # «Вернуть расчёт по отметкам» — снимает прежние исправления дня


class PeriodStatus(enum.StrEnum):
    OPEN = "open"
    CLOSED = "closed"


_kind_column_type = Enum(
    CorrectionKind,
    name="correction_kind",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_status_column_type = Enum(
    PeriodStatus,
    name="period_status",
    native_enum=False,
    length=8,
    values_callable=lambda members: [member.value for member in members],
)


class TimesheetCorrection(Base):
    """Исправление дня (GLOSSARY): строка журнала, отметки не трогает.

    `date_from`…`date_to` — один день у всех видов, кроме отсутствия. `values` — значения вида:
    `time` — `first_in`, `last_out` (UTC, ISO); `absence` — `code`; `overtime` — `minutes`;
    `shift` — смена `ShiftSpec` по местному времени; у `as_scheduled` и `reset` — пусто.
    `reason` — причина из списка отеля на момент исправления (список правится настройкой).
    """

    __tablename__ = "timesheet_corrections"
    __table_args__ = (
        Index("ix_timesheet_corrections_employee_dates", "tenant_id", "employee_id", "date_from"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("timesheet_employees.id", ondelete="CASCADE"), index=True
    )
    date_from: Mapped[date] = mapped_column(Date())
    date_to: Mapped[date] = mapped_column(Date())
    kind: Mapped[CorrectionKind] = mapped_column(_kind_column_type)
    values: Mapped[dict[str, Any]] = mapped_column(JSONB())
    reason: Mapped[str] = mapped_column(String(MAX_REASON_CHARS))
    comment_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TimesheetPeriod(Base):
    """Строка журнала месяца: закрыт (с подтверждением) или открыт заново (с причиной).

    `month` — первое число месяца. Состояние месяца — его последняя строка; строк нет —
    открыт. `proof_ciphertext` — `ConfirmationProof` закрытия (`platform/staff_confirm.py`),
    `reason_ciphertext` — причина повторного открытия.
    """

    __tablename__ = "timesheet_periods"
    __table_args__ = (Index("ix_timesheet_periods_month", "tenant_id", "month", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    month: Mapped[date] = mapped_column(Date())
    status: Mapped[PeriodStatus] = mapped_column(_status_column_type)
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    reason_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
