"""Схемы границ модуля timesheet (P-7): работник табеля, номер в терминале, график, день табеля."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.timesheet.models import (
    MAX_DEPARTMENT_LENGTH,
    MAX_FULL_NAME_LENGTH,
    MAX_PERSONNEL_NUMBER_LENGTH,
    MAX_POSITION_LENGTH,
    MAX_SCHEDULE_NAME_LENGTH,
    ScheduleAccounting,
    ScheduleKind,
    TotalsReason,
)
from hospitality.shared.ports.time_clock import MAX_CLOCK_USER_ID_LENGTH

# Табельный номер и номер в терминале — без пробелов по краям и переносов: ключи сопоставления.
_NUMBER_PATTERN = r"^\S(.*\S)?$"
# Нижние границы дат от опечатки года (Chrome принимает «26» как 0026): график с даты
# пересчитывает дни работника с неё по сегодня одной транзакцией под замком отеля.
MIN_ASSIGNMENT_DATE: Final = date(2000, 1, 1)
MIN_HIRE_DATE: Final = date(1900, 1, 1)


class EmployeeFields(BaseModel):
    """Карточка работника табеля из списка 1С: ФИО, должность, подразделение, даты."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    full_name: str = Field(min_length=1, max_length=MAX_FULL_NAME_LENGTH)
    position: str | None = Field(default=None, max_length=MAX_POSITION_LENGTH)
    department: str | None = Field(default=None, max_length=MAX_DEPARTMENT_LENGTH)
    hired_on: date | None = Field(default=None, ge=MIN_HIRE_DATE)
    dismissed_on: date | None = None
    user_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _dismissed_after_hired(self) -> EmployeeFields:
        if self.hired_on and self.dismissed_on and self.dismissed_on < self.hired_on:
            raise ValueError("dismissed_on is before hired_on")
        return self


class EmployeeCreate(EmployeeFields):
    personnel_number: str = Field(max_length=MAX_PERSONNEL_NUMBER_LENGTH, pattern=_NUMBER_PATTERN)


class EmployeeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    personnel_number: str
    full_name: str
    position: str | None
    department: str | None
    hired_on: date | None
    dismissed_on: date | None
    user_id: uuid.UUID | None
    # Номера в терминале, сопоставленные с работником, по возрастанию.
    clock_user_ids: tuple[str, ...] = ()


class EmployeeImport(BaseModel):
    """Итог «Загрузить список из Excel» (spec 0096 §6): работников в файле и что с ними стало."""

    in_file: int
    added: int
    updated: int
    unchanged: int


class ClockIdRead(BaseModel):
    """Сопоставление номера в терминале: работник или «не работник» (`employee_id` None)."""

    model_config = ConfigDict(from_attributes=True)

    clock_user_id: str
    employee_id: uuid.UUID | None
    mapped_by_id: uuid.UUID | None
    mapped_at: datetime


class UnmappedClockId(BaseModel):
    """«Номер {n} — {k} отметок с {дата}»: номер без сопоставления (spec 0096 §6)."""

    clock_user_id: str
    punches: int
    first_punched_at: datetime


class ClockUserId(BaseModel):
    """Номер в терминале на входе сервиса — та же длина, что у колонки и порта."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(max_length=MAX_CLOCK_USER_ID_LENGTH, pattern=_NUMBER_PATTERN)


MINUTES_PER_DAY: Final = 24 * 60
MAX_BREAK_MINUTES: Final = 240
WEEK_DAYS: Final = 7
MAX_CYCLE_DAYS: Final = 62


class ShiftSpec(BaseModel):
    """Смена графика по местному времени отеля; конец не позже начала — смена через полночь.

    Начало, равное концу, — смена на сутки. `break_minutes` None — перерыв по правилу отеля
    (`TimesheetConfig.break_minutes` из смены длиннее `break_after_hours`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: time
    end: time
    break_minutes: int | None = Field(default=None, ge=0, le=MAX_BREAK_MINUTES)

    @property
    def duration_minutes(self) -> int:
        span = (self.end.hour * 60 + self.end.minute) - (self.start.hour * 60 + self.start.minute)
        return span % MINUTES_PER_DAY or MINUTES_PER_DAY

    @model_validator(mode="after")
    def _shape(self) -> ShiftSpec:
        for moment in (self.start, self.end):
            if moment.second or moment.microsecond or moment.tzinfo is not None:
                raise ValueError("shift time is local HH:MM")
        if self.break_minutes is not None and self.break_minutes >= self.duration_minutes:
            raise ValueError("break is not shorter than the shift")
        return self


class ScheduleFields(BaseModel):
    """График: у `weekly` семь дней с понедельника, у `cycle` — дни цикла; None — выходной."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=MAX_SCHEDULE_NAME_LENGTH)
    kind: ScheduleKind
    accounting: ScheduleAccounting = ScheduleAccounting.DAILY
    # Учётный период суммированного учёта; делитель года — периоды не пересекают 1 января.
    period_months: Literal[1, 2, 3, 4, 6, 12] = 1
    days: tuple[ShiftSpec | None, ...]
    holidays_off: bool = True

    @model_validator(mode="after")
    def _days_fit_kind(self) -> ScheduleFields:
        if self.kind is ScheduleKind.WEEKLY and len(self.days) != WEEK_DAYS:
            raise ValueError("weekly schedule has exactly 7 days")
        if self.kind is ScheduleKind.CYCLE and not 2 <= len(self.days) <= MAX_CYCLE_DAYS:
            raise ValueError(f"cycle schedule has 2..{MAX_CYCLE_DAYS} days")
        if all(day is None for day in self.days):
            raise ValueError("schedule has no shifts")
        return self


class ScheduleRead(ScheduleFields):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime


class AssignmentCreate(BaseModel):
    """Назначить график работнику с даты; `cycle_start` — первый день цикла (умолчание — дата)."""

    model_config = ConfigDict(extra="forbid")

    employee_id: uuid.UUID
    schedule_id: uuid.UUID
    valid_from: date = Field(ge=MIN_ASSIGNMENT_DATE)
    cycle_start: date | None = Field(default=None, ge=MIN_ASSIGNMENT_DATE)


class AssignmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    schedule_id: uuid.UUID
    valid_from: date
    cycle_start: date | None
    assigned_by_id: uuid.UUID | None
    assigned_at: datetime


class DeviationKind(enum.StrEnum):
    """Отклонение дня (§5 п. 4). Надписи экрана — запись founder-review PR #1474."""

    # Ждут решения и не дают закрыть месяц.
    MISSING_IN = "missing_in"
    MISSING_OUT = "missing_out"
    NO_PUNCHES = "no_punches"
    SESSION_TOO_LONG = "session_too_long"
    NO_SCHEDULE = "no_schedule"
    # Для сведения.
    LATE = "late"
    EARLY_LEAVE = "early_leave"
    OVER_SCHEDULE = "over_schedule"
    REST_DAY_PUNCHES = "rest_day_punches"


BLOCKING_DEVIATIONS: Final = frozenset(
    {
        DeviationKind.MISSING_IN,
        DeviationKind.MISSING_OUT,
        DeviationKind.NO_PUNCHES,
        DeviationKind.SESSION_TOO_LONG,
        DeviationKind.NO_SCHEDULE,
    }
)


class Deviation(BaseModel):
    """Отклонение дня; `minutes` — у опоздания, раннего ухода и «сверх графика»."""

    model_config = ConfigDict(frozen=True)

    kind: DeviationKind
    minutes: int | None = None


class DayRead(BaseModel):
    """День табеля: минуты — календарная доля дня; ночные и праздничные — части отработанных."""

    model_config = ConfigDict(from_attributes=True)

    employee_id: uuid.UUID
    work_date: date
    schedule_id: uuid.UUID | None
    shift_start: datetime | None
    shift_end: datetime | None
    rest_day: bool
    scheduled_minutes: int
    first_in: datetime | None
    last_out: datetime | None
    worked_minutes: int
    night_minutes: int
    holiday_minutes: int
    over_schedule_minutes: int
    overtime_minutes: int
    absence_code: str | None
    needs_decision: bool
    # Есть действующее исправление человека (`journal.py`) — «Исправлено вручную».
    corrected: bool = False
    deviations: tuple[Deviation, ...]
    calc_version: int


OvertimeLimitKind = Literal["day", "month", "year"]


class OvertimeUsage(BaseModel):
    """Признанные сверхурочные за сутки, месяц и год против пределов ТК РК ст. 78."""

    day_minutes: int
    month_minutes: int
    year_minutes: int
    day_limit_minutes: int
    month_limit_minutes: int
    year_limit_minutes: int
    exceeded: tuple[OvertimeLimitKind, ...]


class PeriodBalance(BaseModel):
    """Баланс учётного периода суммированного учёта: норма по графику, отработано, разница."""

    period_start: date
    period_end: date
    norm_minutes: int
    norm_to_date_minutes: int
    worked_minutes: int
    difference_minutes: int


class EmployeeBalance(BaseModel):
    employee_id: uuid.UUID
    on_date: date
    overtime: OvertimeUsage
    # Только у суммированного учёта в графике, действующем на `on_date`.
    summarized: PeriodBalance | None


class PunchFileLoad(BaseModel):
    """Итог загрузки выгрузки программы терминалов: отметок в файле и сколько из них новые."""

    in_file: int
    added: int


class ClockSide(enum.StrEnum):
    """Где есть отметка, которой нет на другой стороне сверки (spec 0096 §8)."""

    PROGRAM_ONLY = "program_only"  # «Есть в программе терминалов, нет у нас»
    OURS_ONLY = "ours_only"  # «Есть у нас, нет в программе»


class ClockDiscrepancy(BaseModel):
    side: ClockSide
    clock_user_id: str
    punched_at: datetime
    # Работник, с которым сопоставлен номер; None — номер не сопоставлен или «не работник».
    employee_id: uuid.UUID | None


class ClockReconciliation(BaseModel):
    """«Совпало {matched} · Есть в программе терминалов, нет у нас {program_only} · Есть у нас,
    нет в программе {ours_only}» за местные дни `first_day`…`last_day`, которые покрывает файл.

    Счётчики — полные; в `discrepancies` — первые `MAX_LISTED_DISCREPANCIES` по времени.
    """

    matched: int
    program_only: int
    ours_only: int
    first_day: date | None
    last_day: date | None
    discrepancies: tuple[ClockDiscrepancy, ...]


class ManualTotalsRow(BaseModel):
    """Строка «Сверки с ручным табелем»: итоги вручную против дней табеля по отметкам.

    `manual_*` — None, когда работника нет в файле или такой колонки в файле нет (сравнивается
    то, что есть); `employee_id` — None, когда работника нет среди работников табеля.
    `personnel_number` — None у строки файла по ФИО, чей работник не найден (`full_name` — ФИО
    из файла). Разница — «вручную минус по отметкам». `reason` — причина, выбранная ведущим за
    этот же период раньше, или None.
    """

    personnel_number: str | None
    full_name: str | None = None
    employee_id: uuid.UUID | None
    manual_days: int | None
    manual_minutes: int | None
    days: int
    minutes: int
    reason: TotalsReason | None = None

    @property
    def in_file(self) -> bool:
        return self.manual_days is not None or self.manual_minutes is not None

    @property
    def differs(self) -> bool:
        # Строка по ФИО без найденного работника — всегда в таблице: иначе «… | 0» сочтётся
        # совпавшей, и ведущий не увидит, кого не нашли.
        return (
            self.personnel_number is None
            or not self.in_file
            or self.manual_days not in (None, self.days)
            or self.manual_minutes not in (None, self.minutes)
        )


class TotalsReasonWrite(BaseModel):
    """Выбор ведущего: причина расхождения итогов за период по табельному номеру.

    `reason` None — выбор снять. Период — тот же, что у сверки (`reconcile_manual_totals`).
    """

    model_config = ConfigDict(extra="forbid")

    date_from: date
    date_to: date
    personnel_number: str = Field(
        min_length=1, max_length=MAX_PERSONNEL_NUMBER_LENGTH, pattern=_NUMBER_PATTERN
    )
    reason: TotalsReason | None
