"""Публичный интерфейс модуля timesheet (spec 0096, канон — `modules/requests/api.py`).

Единственная точка входа в модуль снаружи: composition root (проход воркера), кабинет
(#1477) и другие модули импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны
(контракт import-linter). Здесь нет логики, только контракт.
"""

from __future__ import annotations

from hospitality.modules.timesheet.balance import (
    OVERTIME_DAY_LIMIT_MINUTES,
    OVERTIME_MONTH_LIMIT_MINUTES,
    OVERTIME_YEAR_LIMIT_MINUTES,
    employee_balance,
)
from hospitality.modules.timesheet.days import MAX_LIST_DAYS, list_days, recalculate_days
from hospitality.modules.timesheet.employees_file import MAX_IMPORT_EMPLOYEES, import_employees
from hospitality.modules.timesheet.errors import (
    ERR_TIMESHEET_FILE_UNREADABLE,
    ERR_TIMESHEET_NOT_FOUND,
    ERR_TIMESHEET_NUMBER_TAKEN,
)
from hospitality.modules.timesheet.export import export_month
from hospitality.modules.timesheet.files import (
    MAX_LISTED_DISCREPANCIES,
    file_is_source,
    load_punch_file,
    reconcile_clock_file,
)
from hospitality.modules.timesheet.manual_totals import reconcile_manual_totals, set_totals_reason
from hospitality.modules.timesheet.models import (
    PunchSource,
    ScheduleAccounting,
    ScheduleKind,
    TotalsReason,
)
from hospitality.modules.timesheet.schedules import (
    assign_schedule,
    create_schedule,
    get_schedule,
    list_assignments,
    list_schedules,
)
from hospitality.modules.timesheet.schemas import (
    BLOCKING_DEVIATIONS,
    MAX_CYCLE_DAYS,
    AssignmentCreate,
    AssignmentRead,
    ClockDiscrepancy,
    ClockIdRead,
    ClockReconciliation,
    ClockSide,
    DayRead,
    Deviation,
    DeviationKind,
    EmployeeBalance,
    EmployeeCreate,
    EmployeeFields,
    EmployeeImport,
    EmployeeRead,
    ManualTotalsRow,
    OvertimeUsage,
    PeriodBalance,
    PunchFileLoad,
    ScheduleFields,
    ScheduleRead,
    ShiftSpec,
    TotalsReasonWrite,
    UnmappedClockId,
)
from hospitality.modules.timesheet.service import (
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
    "BLOCKING_DEVIATIONS",
    "ERR_CLOCK_SYNC_FAILED",
    "ERR_TIMESHEET_FILE_UNREADABLE",
    "ERR_TIMESHEET_NOT_FOUND",
    "ERR_TIMESHEET_NUMBER_TAKEN",
    "MAX_CYCLE_DAYS",
    "MAX_IMPORT_EMPLOYEES",
    "MAX_LISTED_DISCREPANCIES",
    "MAX_LIST_DAYS",
    "OVERTIME_DAY_LIMIT_MINUTES",
    "OVERTIME_MONTH_LIMIT_MINUTES",
    "OVERTIME_YEAR_LIMIT_MINUTES",
    "AssignmentCreate",
    "AssignmentRead",
    "ClockDiscrepancy",
    "ClockIdRead",
    "ClockReconciliation",
    "ClockSide",
    "DayRead",
    "Deviation",
    "DeviationKind",
    "EmployeeBalance",
    "EmployeeCreate",
    "EmployeeFields",
    "EmployeeImport",
    "EmployeeRead",
    "ManualTotalsRow",
    "OvertimeUsage",
    "PeriodBalance",
    "PunchFileLoad",
    "PunchSource",
    "ScheduleAccounting",
    "ScheduleFields",
    "ScheduleKind",
    "ScheduleRead",
    "ShiftSpec",
    "TotalsReason",
    "TotalsReasonWrite",
    "UnmappedClockId",
    "add_employee",
    "assign_schedule",
    "create_schedule",
    "employee_balance",
    "export_month",
    "file_is_source",
    "get_employee",
    "get_schedule",
    "import_employees",
    "list_assignments",
    "list_days",
    "list_employees",
    "list_schedules",
    "list_unmapped_clock_ids",
    "load_punch_file",
    "map_clock_id",
    "recalculate_days",
    "reconcile_clock_file",
    "reconcile_manual_totals",
    "set_totals_reason",
    "sync_punches",
    "unmap_clock_id",
    "update_employee",
]
