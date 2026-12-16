"""Публичный интерфейс модуля timesheet (spec 0096, канон — `modules/requests/api.py`).

Единственная точка входа в модуль снаружи: composition root (проход воркера), кабинет
(#1477) и другие модули импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны
(контракт import-linter). Здесь нет логики, только контракт.
"""

from __future__ import annotations

from hospitality.modules.timesheet.models import PunchSource
from hospitality.modules.timesheet.schemas import (
    ClockIdRead,
    EmployeeCreate,
    EmployeeFields,
    EmployeeRead,
    UnmappedClockId,
)
from hospitality.modules.timesheet.service import (
    ERR_TIMESHEET_NOT_FOUND,
    ERR_TIMESHEET_NUMBER_TAKEN,
    add_employee,
    get_employee,
    list_employees,
    list_unmapped_clock_ids,
    map_clock_id,
    unmap_clock_id,
    update_employee,
)
from hospitality.modules.timesheet.sync import ERR_CLOCK_SYNC_FAILED, sync_punches

__all__ = [
    "ERR_CLOCK_SYNC_FAILED",
    "ERR_TIMESHEET_NOT_FOUND",
    "ERR_TIMESHEET_NUMBER_TAKEN",
    "ClockIdRead",
    "EmployeeCreate",
    "EmployeeFields",
    "EmployeeRead",
    "PunchSource",
    "UnmappedClockId",
    "add_employee",
    "get_employee",
    "list_employees",
    "list_unmapped_clock_ids",
    "map_clock_id",
    "sync_punches",
    "unmap_clock_id",
    "update_employee",
]
