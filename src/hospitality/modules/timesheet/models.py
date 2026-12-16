"""ORM-модели модуля timesheet: работники, номера в терминале, отметки, синхронизация.

Spec 0096 §4.

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0104 (копия канона 0002). Время — UTC (§9 FOUNDATION), день табеля
считается по поясу отеля (#1476). Графики, дни, исправления и месяцы — следующие задачи серии.

Отметки — только вставка: изменить их функции нет ни у сервиса, ни у кабинета; удаляет их
только ретеншн месяцем целиком (spec 0096 §8). Работник с номером в терминале связан не в
отметке, а в `timesheet_clock_ids`: сопоставление номера отметок не трогает.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import Date, Enum, ForeignKey, Index, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.ports.time_clock import (
    MAX_CLOCK_USER_ID_LENGTH,
    MAX_CURSOR_LENGTH,
    MAX_TERMINAL_KEY_LENGTH,
    ClockDirection,
)
from hospitality.shared.tenancy import current_tenant_id

MAX_PERSONNEL_NUMBER_LENGTH = 32
MAX_FULL_NAME_LENGTH = 255
MAX_POSITION_LENGTH = 120
MAX_DEPARTMENT_LENGTH = 120


class PunchSource(enum.StrEnum):
    """Откуда отметка: синхронизация с источником или файл, загруженный ведущим (§3)."""

    SYNC = "sync"
    FILE = "file"


# Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
_direction_column_type = Enum(
    ClockDirection,
    name="clock_direction",
    native_enum=False,
    length=8,
    values_callable=lambda members: [member.value for member in members],
)
_source_column_type = Enum(
    PunchSource,
    name="punch_source",
    native_enum=False,
    length=8,
    values_callable=lambda members: [member.value for member in members],
)


class TimesheetEmployee(Base):
    """Работник табеля (GLOSSARY): человек из списка 1С отеля, а не учётка кабинета.

    Табельный номер уникален в отеле. `user_id` — необязательная связь с учёткой кабинета.
    ФИО, должность и подразделение — PII (docs/PII_REGISTRY.md), в логи не пишутся.
    """

    __tablename__ = "timesheet_employees"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "personnel_number", name="uq_timesheet_employees_tenant_id_number"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    personnel_number: Mapped[str] = mapped_column(String(MAX_PERSONNEL_NUMBER_LENGTH))
    full_name: Mapped[str] = mapped_column(String(MAX_FULL_NAME_LENGTH))
    position: Mapped[str | None] = mapped_column(String(MAX_POSITION_LENGTH))
    department: Mapped[str | None] = mapped_column(String(MAX_DEPARTMENT_LENGTH))
    hired_on: Mapped[date | None] = mapped_column(Date())
    dismissed_on: Mapped[date | None] = mapped_column(Date())
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class TimesheetClockId(Base):
    """Номер в терминале (GLOSSARY) → работник табеля; `employee_id` NULL — «не работник».

    Номер уникален в отеле: один человек — один номер на всех терминалах. Строки нет —
    номер не сопоставлен, его отметки ждут сопоставления.
    """

    __tablename__ = "timesheet_clock_ids"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "clock_user_id", name="uq_timesheet_clock_ids_tenant_id_clock_user_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    clock_user_id: Mapped[str] = mapped_column(String(MAX_CLOCK_USER_ID_LENGTH))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("timesheet_employees.id", ondelete="CASCADE"), index=True
    )
    mapped_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    mapped_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TimesheetPunch(Base):
    """Отметка (GLOSSARY): терминал, номер в терминале, время, направление — только вставка.

    Ключ «терминал, номер, время» уникален в отеле: повтор пачки и тот же файл дважды
    не задваивают отметок (`ON CONFLICT DO NOTHING`, P-8).
    """

    __tablename__ = "timesheet_punches"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "terminal_key",
            "clock_user_id",
            "punched_at",
            name="uq_timesheet_punches_terminal_clock_time",
        ),
        # День работника — его отметки во времени; месяц отеля — для расчёта и ретеншна.
        Index("ix_timesheet_punches_tenant_clock_time", "tenant_id", "clock_user_id", "punched_at"),
        Index("ix_timesheet_punches_tenant_time", "tenant_id", "punched_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    terminal_key: Mapped[str] = mapped_column(String(MAX_TERMINAL_KEY_LENGTH))
    clock_user_id: Mapped[str] = mapped_column(String(MAX_CLOCK_USER_ID_LENGTH))
    punched_at: Mapped[datetime] = mapped_column(UTCDateTime())
    direction: Mapped[ClockDirection] = mapped_column(_direction_column_type)
    source: Mapped[PunchSource] = mapped_column(_source_column_type)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TimesheetSyncState(Base):
    """Состояние синхронизации отеля с источником отметок — одна строка (spec 0096 §3, §4).

    `cursor` — непрозрачный курсор адаптера; пишется той же транзакцией, что пачка отметок:
    оборванный проход повторит пачку, а не потеряет её. `last_synced_at` — последняя удачная
    синхронизация (для плашки «терминал молчит» и метрики возраста, #1481).
    """

    __tablename__ = "timesheet_sync_state"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    cursor: Mapped[str | None] = mapped_column(String(MAX_CURSOR_LENGTH))
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
