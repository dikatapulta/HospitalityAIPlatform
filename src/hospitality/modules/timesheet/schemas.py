"""Схемы границ модуля timesheet (P-7): работник табеля, номер в терминале, итог синхронизации."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.timesheet.models import (
    MAX_DEPARTMENT_LENGTH,
    MAX_FULL_NAME_LENGTH,
    MAX_PERSONNEL_NUMBER_LENGTH,
    MAX_POSITION_LENGTH,
)
from hospitality.shared.ports.time_clock import MAX_CLOCK_USER_ID_LENGTH

# Табельный номер и номер в терминале — без пробелов по краям и переносов: ключи сопоставления.
_NUMBER_PATTERN = r"^\S(.*\S)?$"


class EmployeeFields(BaseModel):
    """Карточка работника табеля из списка 1С: ФИО, должность, подразделение, даты."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    full_name: str = Field(min_length=1, max_length=MAX_FULL_NAME_LENGTH)
    position: str | None = Field(default=None, max_length=MAX_POSITION_LENGTH)
    department: str | None = Field(default=None, max_length=MAX_DEPARTMENT_LENGTH)
    hired_on: date | None = None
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
