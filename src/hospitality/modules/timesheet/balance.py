"""Баланс работника: признанные сверхурочные против пределов закона и баланс учётного
периода суммированного учёта (spec 0096 §5 п. 5). Только числа: сверхурочные признаёт человек.

Норма периода — сумма смен графика без перерывов по датам смен; отработано — отработанные
и признанные сверхурочные минуты дней периода по `on_date` включительно.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.days import date_range, hotel_config, load_assignments
from hospitality.modules.timesheet.errors import ERR_TIMESHEET_NOT_FOUND
from hospitality.modules.timesheet.models import (
    ScheduleAccounting,
    TimesheetDay,
    TimesheetEmployee,
    TimesheetSchedule,
)
from hospitality.modules.timesheet.plan import AssignedSchedule, plan_days
from hospitality.modules.timesheet.schemas import (
    EmployeeBalance,
    OvertimeLimitKind,
    OvertimeUsage,
    PeriodBalance,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError

# Пределы сверхурочных — ТК РК ст. 78: два часа в сутки (п. 1), 12 часов в месяц и 120 часов
# в год (п. 2). Закон, а не правило отеля; час в сутки для вредных работ отелю не нужен.
OVERTIME_DAY_LIMIT_MINUTES: Final = 2 * 60
OVERTIME_MONTH_LIMIT_MINUTES: Final = 12 * 60
OVERTIME_YEAR_LIMIT_MINUTES: Final = 120 * 60


async def employee_balance(employee_id: uuid.UUID, on_date: date) -> EmployeeBalance:
    """Признанные сверхурочные против пределов ст. 78 и баланс суммированного учёта."""
    year_start = date(on_date.year, 1, 1)
    async with session_scope() as session:
        employee = await session.get(TimesheetEmployee, employee_id)
        if employee is None:
            raise AppError(
                code=ERR_TIMESHEET_NOT_FOUND,
                message=f"Employee {employee_id} not found",
                status_code=404,
            )
        result = await session.execute(
            select(
                TimesheetDay.work_date, TimesheetDay.worked_minutes, TimesheetDay.overtime_minutes
            ).where(
                TimesheetDay.employee_id == employee_id,
                TimesheetDay.work_date.between(year_start, on_date),
            )
        )
        rows = [(day, worked, overtime) for day, worked, overtime in result]
        assignments = (await load_assignments(session, [employee_id])).get(employee_id, [])
        accounting = await _accounting(session, assignments, on_date)
    overtime = _overtime([(day, minutes) for day, _, minutes in rows], on_date)
    summarized = None
    if accounting is not None and accounting[0] is ScheduleAccounting.SUMMARIZED:
        summarized = await _period_balance(employee, assignments, rows, on_date, accounting[1])
    return EmployeeBalance(
        employee_id=employee_id, on_date=on_date, overtime=overtime, summarized=summarized
    )


async def _period_balance(
    employee: TimesheetEmployee,
    assignments: Sequence[AssignedSchedule],
    rows: Sequence[tuple[date, int, int]],
    on_date: date,
    months: int,
) -> PeriodBalance:
    config = await hotel_config()
    start, end = _period(on_date, months)
    plans = plan_days(
        assignments,
        date_range(start, end),
        zone=config.tzinfo,
        holidays=frozenset(config.holidays),
        rules=config.timesheet,
        employed_from=employee.hired_on,
        employed_to=employee.dismissed_on,
    )
    norm = {day: plan.shift.net_seconds / 60 if plan.shift else 0.0 for day, plan in plans.items()}
    norm_to_date = round(sum(value for day, value in norm.items() if day <= on_date))
    worked = sum(minutes + overtime for day, minutes, overtime in rows if start <= day <= on_date)
    return PeriodBalance(
        period_start=start,
        period_end=end,
        norm_minutes=round(sum(norm.values())),
        norm_to_date_minutes=norm_to_date,
        worked_minutes=worked,
        difference_minutes=worked - norm_to_date,
    )


def _overtime(rows: Sequence[tuple[date, int]], on_date: date) -> OvertimeUsage:
    day = sum(minutes for when, minutes in rows if when == on_date)
    month = sum(minutes for when, minutes in rows if when.month == on_date.month)
    year = sum(minutes for _, minutes in rows)
    used: dict[OvertimeLimitKind, tuple[int, int]] = {
        "day": (day, OVERTIME_DAY_LIMIT_MINUTES),
        "month": (month, OVERTIME_MONTH_LIMIT_MINUTES),
        "year": (year, OVERTIME_YEAR_LIMIT_MINUTES),
    }
    return OvertimeUsage(
        day_minutes=day,
        month_minutes=month,
        year_minutes=year,
        day_limit_minutes=OVERTIME_DAY_LIMIT_MINUTES,
        month_limit_minutes=OVERTIME_MONTH_LIMIT_MINUTES,
        year_limit_minutes=OVERTIME_YEAR_LIMIT_MINUTES,
        exceeded=tuple(kind for kind, (value, limit) in used.items() if value > limit),
    )


def _period(on_date: date, months: int) -> tuple[date, date]:
    """Учётный период с `on_date`: периоды по `months` месяцев от 1 января."""
    first_month = (on_date.month - 1) // months * months + 1
    start = date(on_date.year, first_month, 1)
    next_month = first_month + months
    end = (
        date(on_date.year + 1, 1, 1) if next_month > 12 else date(on_date.year, next_month, 1)
    ) - timedelta(days=1)
    return start, end


async def _accounting(
    session: AsyncSession, assignments: Sequence[AssignedSchedule], on_date: date
) -> tuple[ScheduleAccounting, int] | None:
    current = [item for item in assignments if item.valid_from <= on_date]
    if not current:
        return None
    schedule = await session.get(
        TimesheetSchedule, max(current, key=lambda item: item.valid_from).schedule_id
    )
    return (schedule.accounting, schedule.period_months) if schedule is not None else None
