"""Табель месяца файлом для 1С (spec 0096 §7, #1478): снимок дней и итогов — в порт бухгалтерии.

Модуль считает всё, что ляжет в файл, а раскладка — дело адаптера `AccountingPort`. Клетка
дня — виды времени, сумма часов которых равна отработанному («Я 4 Н 7» — 11 часов):
ночные — всегда «Н», праздничные и выходные вне ночи — «РВ», остальное — «Я»; признанные
сверхурочные — «С» сверх них; код отсутствия — без часов; выходной по графику без работы — «В».
Итоги строки — числа дня как есть: «Ночных» и «Выходные и праздники» — части «Часов» и могут
пересекаться (ночь в праздник входит в оба). Коды — `TimesheetConfig.codes` отеля.

Лист «Исправления» — строки журнала, задевающие месяц, по времени записи: день (у отсутствия на
несколько дней — первый), работник, «что изменено» (`journal.change_text`), причина, кто и когда
по поясу отеля; комментария в файле нет. Шапка «Закрыт {дата}, {кто}» — по последней строке
журнала месяца, если она «закрыт». Файл не хранится.
"""

from __future__ import annotations

import calendar
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import and_, or_, select

from hospitality.modules.timesheet.days import hotel_config
from hospitality.modules.timesheet.journal import change_text, latest_periods, ordered
from hospitality.modules.timesheet.models import TimesheetDay, TimesheetEmployee
from hospitality.modules.timesheet.month_models import PeriodStatus, TimesheetCorrection
from hospitality.platform.config import load_tenant_name
from hospitality.platform.staff_team import list_tenant_members
from hospitality.platform.timesheet_config import TimesheetCodes
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.accounting import (
    ExportFile,
    TimesheetCorrectionRow,
    TimesheetDayEntry,
    TimesheetDocument,
    TimesheetEmployeeRow,
    get_accounting,
)
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_CENT: Final = Decimal("0.01")
# Автор исправления, чья учётка стёрта или выведена из отеля.
_NOBODY: Final = "—"


async def export_month(month: date, *, actor_user_id: uuid.UUID) -> ExportFile:
    """Файл табеля месяца `month` (любое число месяца) через порт бухгалтерии."""
    first = month.replace(day=1)
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    config = await hotel_config()
    async with platform_session_scope() as session:
        hotel = await load_tenant_name(session, current_tenant_id())
    async with session_scope() as session:
        days = (
            await session.scalars(
                select(TimesheetDay).where(TimesheetDay.work_date.between(first, last))
            )
        ).all()
        corrections = ordered(
            await session.scalars(
                select(TimesheetCorrection).where(
                    TimesheetCorrection.date_from <= last, TimesheetCorrection.date_to >= first
                )
            )
        )
        period = (await latest_periods(session, first, first)).get(first)
        with_days = {day.employee_id for day in days} | {row.employee_id for row in corrections}
        employees = (
            await session.scalars(
                select(TimesheetEmployee).where(
                    or_(
                        TimesheetEmployee.id.in_(with_days),
                        and_(
                            or_(
                                TimesheetEmployee.hired_on.is_(None),
                                TimesheetEmployee.hired_on <= last,
                            ),
                            or_(
                                TimesheetEmployee.dismissed_on.is_(None),
                                TimesheetEmployee.dismissed_on >= first,
                            ),
                        ),
                    )
                )
            )
        ).all()
    codes = config.timesheet.codes
    absence = absence_codes(codes)
    by_employee: dict[uuid.UUID, dict[date, TimesheetDay]] = {}
    for day in days:
        by_employee.setdefault(day.employee_id, {})[day.work_date] = day
    in_order = sorted(
        employees,
        key=lambda item: (
            not item.department,
            item.department or "",
            item.full_name.casefold(),
            item.personnel_number,
        ),
    )
    names = {
        member.user_id: member.display_name
        for member in await list_tenant_members(current_tenant_id())
    }
    closed = period if period is not None and period.status is PeriodStatus.CLOSED else None
    people = {item.id: item for item in employees}
    sheet = TimesheetDocument(
        hotel=hotel,
        month=first,
        trial=config.timesheet.trial,
        closed_on=closed.created_at.astimezone(config.tzinfo).date() if closed else None,
        closed_by=names.get(closed.actor_user_id, _NOBODY)
        if closed and closed.actor_user_id
        else None,
        absence_codes=absence,
        employees=tuple(
            employee_row(item, by_employee.get(item.id, {}), first, last, codes, absence)
            for item in in_order
        ),
        corrections=tuple(
            TimesheetCorrectionRow(
                work_date=max(row.date_from, first),
                personnel_number=people[row.employee_id].personnel_number,
                full_name=people[row.employee_id].full_name,
                change=change_text(row, config.tzinfo),
                reason=row.reason,
                author=names.get(row.created_by_id, _NOBODY) if row.created_by_id else _NOBODY,
                made_at=row.created_at.astimezone(config.tzinfo),
            )
            for row in corrections
        ),
    )
    accounting = get_accounting()
    exported = await accounting.export_timesheet(sheet)
    logger.info(
        "timesheet.exported",
        employees=len(sheet.employees),
        days=len(days),
        backend=accounting.backend,
        user_id=str(actor_user_id),
    )
    return exported


def absence_codes(codes: TimesheetCodes) -> tuple[str, ...]:
    """Коды отсутствия — столбцы «дней по кодам» в итогах."""
    return (
        codes.vacation,
        codes.sick_leave,
        codes.business_trip,
        codes.unpaid_leave,
        codes.unexplained_absence,
        codes.truancy,
    )


def employee_row(
    employee: TimesheetEmployee,
    days: dict[date, TimesheetDay],
    first: date,
    last: date,
    codes: TimesheetCodes,
    absence: Sequence[str],
) -> TimesheetEmployeeRow:
    month_days = [first.replace(day=number) for number in range(1, last.day + 1)]
    stored = [days[day] for day in month_days if day in days]
    absences = Counter(day.absence_code for day in stored if day.absence_code)
    return TimesheetEmployeeRow(
        personnel_number=employee.personnel_number,
        full_name=employee.full_name,
        position=employee.position or "",
        department=employee.department or "",
        days=tuple(day_entries(days[day], codes) if day in days else () for day in month_days),
        days_worked=sum(1 for day in stored if day.worked_minutes > 0),
        hours=hours(sum(day.worked_minutes for day in stored)),
        night_hours=hours(sum(day.night_minutes for day in stored)),
        holiday_hours=hours(sum(day.holiday_minutes for day in stored)),
        overtime_hours=hours(sum(day.overtime_minutes for day in stored)),
        absence_days=tuple(absences[code] for code in absence),
    )


def day_entries(day: TimesheetDay, codes: TimesheetCodes) -> tuple[TimesheetDayEntry, ...]:
    """Виды времени дня: сумма часов — отработанное, сверхурочные и отсутствие — сверх."""
    entries: list[TimesheetDayEntry] = []
    if day.absence_code:
        entries.append(TimesheetDayEntry(code=day.absence_code))
    worked = day.worked_minutes
    night = min(day.night_minutes, worked)
    rest = min(day.holiday_minutes, worked - night)
    for code, minutes in (
        (codes.worked, worked - night - rest),
        (codes.night, night),
        (codes.weekend_or_holiday, rest),
        (codes.overtime, day.overtime_minutes),
    ):
        if minutes > 0:
            entries.append(TimesheetDayEntry(code=code, hours=hours(minutes)))
    if not entries and day.rest_day and day.shift_start is None:
        entries.append(TimesheetDayEntry(code=codes.day_off))
    return tuple(entries)


def hours(minutes: int) -> Decimal:
    """Часы десятичной дробью до сотых (spec 0096 §9: «в файле часы десятичной дробью»)."""
    return (Decimal(minutes) / 60).quantize(_CENT, rounding=ROUND_HALF_UP)
