"""ORM-модели модуля timesheet: работники, номера в терминале, отметки, синхронизация,
графики и дни табеля.

Spec 0096 §4.

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграциях 0104, 0108 и 0109 (копия канона 0002). Время — UTC (§9 FOUNDATION), день
табеля — дата по поясу отеля. Исправления и месяцы — `month_models.py` (#1477).

Отметки — только вставка: изменить их функции нет ни у сервиса, ни у кабинета; удаляет их
только ретеншн месяцем целиком (spec 0096 §8). Работник с номером в терминале связан не в
отметке, а в `timesheet_clock_ids`: сопоставление номера отметок не трогает.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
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
MAX_SCHEDULE_NAME_LENGTH = 120
MAX_DAY_CODE_LENGTH = 4


class PunchSource(enum.StrEnum):
    """Откуда отметка: синхронизация с источником или файл, загруженный ведущим (§3)."""

    SYNC = "sync"
    FILE = "file"


class ScheduleKind(enum.StrEnum):
    """Вид графика (§4): по дням недели или сменный цикл от первого дня цикла."""

    WEEKLY = "weekly"
    CYCLE = "cycle"


class TotalsReason(enum.StrEnum):
    """Причина расхождения итогов ручного табеля с табелем по отметкам (§8, «Сверка»)."""

    MANUAL_ERROR = "manual_error"
    NO_PUNCHES = "no_punches"
    WRONG_SCHEDULE = "wrong_schedule"
    CALC_RULE = "calc_rule"
    OTHER = "other"


class ScheduleAccounting(enum.StrEnum):
    """Учёт рабочего времени (§4): подённый или суммированный за учётный период (ТК ст. 75)."""

    DAILY = "daily"
    SUMMARIZED = "summarized"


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
_reason_column_type = Enum(
    TotalsReason,
    name="totals_reason",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_kind_column_type = Enum(
    ScheduleKind,
    name="schedule_kind",
    native_enum=False,
    length=8,
    values_callable=lambda members: [member.value for member in members],
)
_accounting_column_type = Enum(
    ScheduleAccounting,
    name="schedule_accounting",
    native_enum=False,
    length=12,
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
    синхронизация (метрика возраста, #1481).
    """

    __tablename__ = "timesheet_sync_state"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    cursor: Mapped[str | None] = mapped_column(String(MAX_CURSOR_LENGTH))
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Источник не признал курсор — журнал читается с начала (миграция 0111, плашка ведущему).
    log_reset_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class TimesheetSchedule(Base):
    """График (GLOSSARY): смены по дням недели или сменный цикл — данные отеля (NG-7).

    `days` — массив JSONB: у `weekly` семь элементов с понедельника, у `cycle` — дни цикла;
    элемент — смена `{"start": "HH:MM", "end": "HH:MM", "break_minutes": n | null}` по местному
    времени отеля или `null` — выходной. Форму держит `ScheduleFields` на границе. Смены графика
    не правятся: другой режим — новый график и назначение с даты, иначе правка задним числом
    переписала бы прошлые дни табеля.
    """

    __tablename__ = "timesheet_schedules"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    name: Mapped[str] = mapped_column(String(MAX_SCHEDULE_NAME_LENGTH))
    kind: Mapped[ScheduleKind] = mapped_column(_kind_column_type)
    accounting: Mapped[ScheduleAccounting] = mapped_column(_accounting_column_type)
    # Учётный период суммированного учёта в месяцах; периоды отсчитываются от 1 января.
    period_months: Mapped[int] = mapped_column(SmallInteger())
    days: Mapped[list[Any]] = mapped_column(JSONB())
    # Праздник из `TenantConfig.holidays` — выходной по этому графику (обычно у пятидневки).
    holidays_off: Mapped[bool] = mapped_column(Boolean())
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TimesheetScheduleAssignment(Base):
    """Назначение графика работнику с даты; действует до следующего назначения.

    Одно назначение на работника и дату: повтор на ту же дату заменяет график (P-8).
    `cycle_start` — первый день цикла у `cycle` (умолчание — дата назначения).
    """

    __tablename__ = "timesheet_schedule_assignments"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "employee_id",
            "valid_from",
            name="uq_timesheet_schedule_assignments_employee_from",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("timesheet_employees.id", ondelete="CASCADE"), index=True
    )
    schedule_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("timesheet_schedules.id", ondelete="RESTRICT"), index=True
    )
    valid_from: Mapped[date] = mapped_column(Date())
    cycle_start: Mapped[date | None] = mapped_column(Date())
    assigned_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    assigned_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TimesheetDay(Base):
    """День табеля (GLOSSARY) `(работник, дата по поясу отеля)` — итог расчёта §5.

    Пересчитывается из отметок, графика и исправлений (`days.py`), руками не правится:
    исправление — строка журнала `timesheet_corrections`. Минуты дня — его календарная доля
    (смена через полночь делится); `night_minutes` и `holiday_minutes` — части `worked_minutes`.
    Приход, уход, «сверх графика» и отклонения — у даты смены. `deviations` — массив
    `{"kind", "minutes"}` (`DeviationKind`).
    """

    __tablename__ = "timesheet_days"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "employee_id", "work_date", name="uq_timesheet_days_employee_date"
        ),
        Index("ix_timesheet_days_tenant_date", "tenant_id", "work_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("timesheet_employees.id", ondelete="CASCADE"), index=True
    )
    work_date: Mapped[date] = mapped_column(Date())
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("timesheet_schedules.id", ondelete="SET NULL")
    )
    shift_start: Mapped[datetime | None] = mapped_column(UTCDateTime())
    shift_end: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # По графику выходной или праздник.
    rest_day: Mapped[bool] = mapped_column(Boolean())
    scheduled_minutes: Mapped[int] = mapped_column(Integer())
    first_in: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_out: Mapped[datetime | None] = mapped_column(UTCDateTime())
    worked_minutes: Mapped[int] = mapped_column(Integer())
    night_minutes: Mapped[int] = mapped_column(Integer())
    holiday_minutes: Mapped[int] = mapped_column(Integer())
    over_schedule_minutes: Mapped[int] = mapped_column(Integer())
    # Признанные сверхурочные и код отсутствия ставит только исправление человека.
    overtime_minutes: Mapped[int] = mapped_column(Integer())
    absence_code: Mapped[str | None] = mapped_column(String(MAX_DAY_CODE_LENGTH))
    needs_decision: Mapped[bool] = mapped_column(Boolean())
    # Есть действующее исправление человека — карандаш «Исправлено вручную» (миграция 0110).
    corrected: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    deviations: Mapped[list[Any]] = mapped_column(JSONB())
    calc_version: Mapped[int] = mapped_column(SmallInteger())
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TimesheetTotalsReason(Base):
    """Причина расхождения итогов за период по табельному номеру — выбор ведущего табель.

    Файл итогов не хранится (spec 0096 §8): строка держит только ключ «период, табельный
    номер» и выбранную причину, чтобы повторная сверка за тот же период её показала. Одна
    строка на ключ: новый выбор заменяет прежний, «не выбрано» удаляет строку.
    """

    __tablename__ = "timesheet_totals_reasons"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "date_from",
            "date_to",
            "personnel_number",
            name="uq_timesheet_totals_reasons_period_number",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    date_from: Mapped[date] = mapped_column(Date())
    date_to: Mapped[date] = mapped_column(Date())
    personnel_number: Mapped[str] = mapped_column(String(MAX_PERSONNEL_NUMBER_LENGTH))
    reason: Mapped[TotalsReason] = mapped_column(_reason_column_type)
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
