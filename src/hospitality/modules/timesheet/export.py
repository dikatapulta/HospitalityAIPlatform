"""Табель месяца файлом для 1С (spec 0096 §7, #1478): снимок дней и итогов — в порт бухгалтерии.

Модуль считает всё, что ляжет в файл, а раскладка — дело адаптера `TimesheetAccounting`. Клетка
дня — виды времени, сумма часов которых равна отработанному («Я 4 Н 7» — 11 часов):
ночные — всегда «Н», праздничные и выходные вне ночи — «РВ», остальное — «Я»; признанные
сверхурочные — «С» сверх них; код отсутствия — без часов; выходной по графику без работы — «В».
Итоги строки — числа дня как есть: «Ночных» и «Выходные и праздники» — части «Часов» и могут
пересекаться (ночь в праздник входит в оба). Коды — `TimesheetConfig.codes` отеля; дни с кодом
без часов считаются по смыслу кода (`AbsenceKind`), графу каждому смыслу ставит адаптер. График
строки — названия графиков месяца: действующий на 1-е число и назначенные позже в этом месяце.

Лист «Исправления» — строки журнала, задевающие месяц, по времени записи: день (у отсутствия на
несколько дней — первый), работник, «что изменено» (`journal.change_text`), причина, кто и когда
по поясу отеля; комментария в файле нет. Шапка «Закрыт {дата}, {кто}» — по последней строке
журнала месяца, если она «закрыт». Файл не хранится.
"""

from __future__ import annotations

import calendar
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import and_, or_, select

from hospitality.modules.timesheet.days import hotel_config
from hospitality.modules.timesheet.journal import change_text, latest_periods, ordered
from hospitality.modules.timesheet.models import (
    TimesheetDay,
    TimesheetEmployee,
    TimesheetSchedule,
    TimesheetScheduleAssignment,
)
from hospitality.modules.timesheet.month_models import PeriodStatus, TimesheetCorrection
from hospitality.platform.config import load_tenant_name
from hospitality.platform.staff_team import list_tenant_members
from hospitality.platform.timesheet_config import TimesheetCodes
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.accounting.timesheet import (
    AbsenceKind,
    TimesheetCorrectionRow,
    TimesheetDayEntry,
    TimesheetDocument,
    TimesheetEmployeeRow,
    get_timesheet_accounting,
)
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_CENT: Final = Decimal("0.01")
# Автор исправления, чья учётка стёрта или выведена из отеля.
_NOBODY: Final = "—"


async def months_with_days() -> list[date]:
    """Первые числа месяцев, где у отеля есть дни табеля или исправления, по порядку —
    табели месяцами в выгрузке оффбординга (spec 0113 §2.1)."""
    async with session_scope() as session:
        months = {
            day.replace(day=1)
            for day in await session.scalars(select(TimesheetDay.work_date).distinct())
        }
        spans = await session.execute(
            select(TimesheetCorrection.date_from, TimesheetCorrection.date_to).distinct()
        )
        for date_from, date_to in spans:
            month = date_from.replace(day=1)
            while month <= date_to:
                months.add(month)
                month = (month + timedelta(days=32)).replace(day=1)
    return sorted(months)


async def export_month(month: date, *, actor_user_id: uuid.UUID | None) -> ExportFile:
    """Файл табеля месяца `month` (любое число месяца) через порт бухгалтерии; `actor_user_id`
    `None` — выгрузка командой оператора (spec 0113), а не сотрудником."""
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
        assigned: dict[uuid.UUID, list[tuple[date, str]]] = {}
        for employee_id, valid_from, name in await session.execute(
            select(
                TimesheetScheduleAssignment.employee_id,
                TimesheetScheduleAssignment.valid_from,
                TimesheetSchedule.name,
            )
            .join(
                TimesheetSchedule, TimesheetSchedule.id == TimesheetScheduleAssignment.schedule_id
            )
            .where(TimesheetScheduleAssignment.valid_from <= last)
        ):
            assigned.setdefault(employee_id, []).append((valid_from, name))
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
            employee_row(
                item,
                by_employee.get(item.id, {}),
                schedule_names(assigned.get(item.id, ()), first),
                (first, last),
                codes,
                absence,
            )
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
    accounting = get_timesheet_accounting()
    exported = await accounting.export_timesheet(sheet)
    logger.info(
        "timesheet.exported",
        employees=len(sheet.employees),
        days=len(days),
        backend=accounting.backend,
        user_id=str(actor_user_id) if actor_user_id else None,
    )
    return exported


def absence_codes(codes: TimesheetCodes) -> dict[AbsenceKind, str]:
    """Коды дня без часов по смыслу — ими ведущий отмечает день, по ним итоги «дней с кодом»."""
    return {kind: getattr(codes, kind.value) for kind in AbsenceKind}


def schedule_names(assigned: Iterable[tuple[date, str]], first: date) -> str:
    """«Пятидневка; 2/2 день»: назначения не позже конца месяца, раньше 1-го — только последнее."""
    names: list[str] = []
    for valid_from, name in sorted(assigned):
        if valid_from <= first:
            names = [name]
        elif not names or names[-1] != name:
            names.append(name)
    return "; ".join(names)


def employee_row(
    employee: TimesheetEmployee,
    days: dict[date, TimesheetDay],
    schedule: str,
    month: tuple[date, date],
    codes: TimesheetCodes,
    absence: Mapping[AbsenceKind, str],
) -> TimesheetEmployeeRow:
    first, last = month
    month_days = [first.replace(day=number) for number in range(1, last.day + 1)]
    stored = [days[day] for day in month_days if day in days]
    absences = Counter(day.absence_code for day in stored if day.absence_code)
    return TimesheetEmployeeRow(
        personnel_number=employee.personnel_number,
        full_name=employee.full_name,
        position=employee.position or "",
        department=employee.department or "",
        schedule=schedule,
        days=tuple(day_entries(days[day], codes) if day in days else () for day in month_days),
        days_worked=sum(1 for day in stored if day.worked_minutes > 0),
        hours=hours(sum(day.worked_minutes for day in stored)),
        night_hours=hours(sum(day.night_minutes for day in stored)),
        holiday_hours=hours(sum(day.holiday_minutes for day in stored)),
        overtime_hours=hours(sum(day.overtime_minutes for day in stored)),
        absence_days={kind: absences[code] for kind, code in absence.items()},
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
