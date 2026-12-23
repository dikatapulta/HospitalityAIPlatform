"""Экраны «Табеля»: вкладки «Работники», «Графики» (spec 0096 §6; #1477) и «Сверка» (§8; #1479);
общее страницы — шапка и вкладки. Вкладки месяца — `timesheet_month.py`.

Данные — только через `modules/timesheet/api.py`; здесь — строки экрана по-русски. Дни
недели и сутки — местное время отеля: «сегодня» для колонки «График» — по его поясу.
Надписи — запись founder-review PR #1474 и PR этой задачи.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any, Final

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import plural
from hospitality.staff_portal import timesheet

TAB_MONTH: Final = "month"
TAB_ATTENTION: Final = "attention"
TAB_WORKERS: Final = "workers"
TAB_SCHEDULES: Final = "schedules"
TAB_RECONCILE: Final = "reconcile"
_TABS: Final = (
    (TAB_MONTH, "Табель"),
    (TAB_ATTENTION, "Требует внимания"),
    (TAB_WORKERS, "Работники"),
    (TAB_SCHEDULES, "Графики"),
    (TAB_RECONCILE, "Сверка"),
)

WEEKDAYS: Final = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
KIND_LABELS: Final = {
    timesheet_api.ScheduleKind.WEEKLY: "По дням недели",
    timesheet_api.ScheduleKind.CYCLE: "Сменный цикл",
}
ACCOUNTING_LABELS: Final = {
    timesheet_api.ScheduleAccounting.DAILY: "Обычный",
    timesheet_api.ScheduleAccounting.SUMMARIZED: "Суммированный",
}
PERIOD_CHOICES: Final = (1, 2, 3, 4, 6, 12)
NO_SCHEDULE: Final = "Не назначен"
UPCOMING: Final = "{name} с {date}"
DISMISSED: Final = "Уволен с {date}"
REST_DAY: Final = "выходной"
SHIFT: Final = "{label} {start}–{end}"
SHIFT_BREAK: Final = "{label} {start}–{end}, перерыв {minutes} мин"
SUMMARIZED_PERIOD: Final = "Суммированный, период {months} мес."
HOLIDAYS_OFF: Final = "в праздники — выходной"
HOLIDAYS_ON: Final = "праздники — по графику"
EMPLOYEES_ON: Final = "Работников по графику сейчас: {count}"
SHORT_CLOCK_NUMBER: Final = 6
MASK: Final = "••••"


def _day(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def unmapped_banner(count: int) -> str:
    """Плашка «{n} номеров терминала не сопоставлены с работниками.» с формой при числе."""
    noun = plural(count, "номер", "номера", "номеров")
    verb = "не сопоставлен" if noun == "номер" else "не сопоставлены"
    return f"{count} {noun} терминала {verb} с работниками."


def shown_clock_number(number: str) -> str:
    """Номер в терминале на экране: у отеля это бывает ИИН работника (#1597), поэтому номер
    длиннее `SHORT_CLOCK_NUMBER` знаков — последними четырьмя, «••••0123»; короткий — как есть."""
    if len(number) <= SHORT_CLOCK_NUMBER:
        return number
    return MASK + number[-4:]


def unmapped_line(
    row: timesheet_api.UnmappedClockId, config: TenantConfig, *, full: bool = False
) -> str:
    """«Номер {n} — {k} отметок с {дата}»; дата — по поясу отеля. Номер целиком — только
    ведущему табель (`full`): по нему он находит человека, чтобы сопоставить."""
    number = row.clock_user_id if full else shown_clock_number(row.clock_user_id)
    punches = plural(row.punches, "отметка", "отметки", "отметок")
    since = _day(row.first_punched_at.astimezone(config.tzinfo).date())
    return f"Номер {number} — {row.punches} {punches} с {since}"


def hotel_today(config: TenantConfig) -> date:
    return utc_now().astimezone(config.tzinfo).date()


def tabs(staff: StaffContext, current: str) -> list[dict[str, Any]]:
    """Вкладки; «Табель» — адрес раздела из меню. Выбранный месяц между вкладками месяца
    переносит шаблон (`month_value`)."""
    base = f"/staff/{staff.tenant_slug}/timesheet"
    return [
        {
            "key": key,
            "title": title,
            "href": base if key == TAB_MONTH else f"{base}/{key}",
            "current": key == current,
        }
        for key, title in _TABS
    ]


def _schedule_label(
    assignments: Sequence[timesheet_api.AssignmentRead], names: dict[uuid.UUID, str], today: date
) -> str:
    """Действующий сегодня график; нет — ближайший будущий с датой; нет и его — «Не назначен»."""
    current = [item for item in assignments if item.valid_from <= today]
    if current:
        return names.get(current[-1].schedule_id, NO_SCHEDULE)
    upcoming = [item for item in assignments if item.valid_from > today]
    if upcoming:
        first = upcoming[0]
        return UPCOMING.format(name=names.get(first.schedule_id, ""), date=_day(first.valid_from))
    return NO_SCHEDULE


def _employee_row(
    employee: timesheet_api.EmployeeRead,
    assignments: Sequence[timesheet_api.AssignmentRead],
    names: dict[uuid.UUID, str],
    today: date,
) -> dict[str, Any]:
    return {
        "id": str(employee.id),
        "full_name": employee.full_name,
        "personnel_number": employee.personnel_number,
        "position": employee.position or "",
        "department": employee.department or "",
        "hired_on": employee.hired_on.isoformat() if employee.hired_on else "",
        "dismissed_on": employee.dismissed_on.isoformat() if employee.dismissed_on else "",
        "dismissed": DISMISSED.format(date=_day(employee.dismissed_on))
        if employee.dismissed_on
        else None,
        "schedule": _schedule_label(assignments, names, today),
        "clock_ids": [
            {"value": number, "shown": shown_clock_number(number)}
            for number in employee.clock_user_ids
        ],
    }


async def workers_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    employees = await timesheet_api.list_employees()
    schedules = await timesheet_api.list_schedules()
    names = {schedule.id: schedule.name for schedule in schedules}
    by_employee: dict[uuid.UUID, list[timesheet_api.AssignmentRead]] = {}
    for assignment in await timesheet_api.list_assignments():
        by_employee.setdefault(assignment.employee_id, []).append(assignment)
    unmapped = await timesheet_api.list_unmapped_clock_ids()
    today = hotel_today(config)
    keeper = timesheet.can_edit(staff)
    return {
        "employees": [
            _employee_row(employee, by_employee.get(employee.id, ()), names, today)
            for employee in employees
        ],
        # «Сопоставить» — с работником, который ещё не уволен к сегодняшнему дню.
        "employee_choices": [
            {"id": str(employee.id), "label": f"{employee.full_name} · {employee.personnel_number}"}
            for employee in employees
            if employee.dismissed_on is None or employee.dismissed_on >= today
        ],
        "schedule_choices": [
            {"id": str(schedule.id), "label": schedule.name, "cycle": _is_cycle(schedule)}
            for schedule in schedules
        ],
        # Номер целиком — только ведущему: формы «Сопоставить» и «Не работник» есть только у него.
        "unmapped": [
            {
                "clock_user_id": row.clock_user_id if keeper else None,
                "line": unmapped_line(row, config, full=keeper),
            }
            for row in unmapped
        ],
        "unmapped_banner": unmapped_banner(len(unmapped)) if unmapped else None,
        # «Не работник» по ошибке снимает «Отвязать»: номер целиком — только ведущему.
        "not_employee": [
            {"value": number if keeper else None, "shown": shown_clock_number(number)}
            for number in await timesheet_api.list_not_employee_clock_ids()
        ],
        "today": today.isoformat(),
    }


def _is_cycle(schedule: timesheet_api.ScheduleRead) -> bool:
    return schedule.kind is timesheet_api.ScheduleKind.CYCLE


def _day_label(schedule: timesheet_api.ScheduleRead, index: int) -> str:
    return f"День {index + 1}" if _is_cycle(schedule) else WEEKDAYS[index]


def _shift_line(label: str, shift: timesheet_api.ShiftSpec | None) -> str:
    if shift is None:
        return f"{label} {REST_DAY}"
    start, end = shift.start.strftime("%H:%M"), shift.end.strftime("%H:%M")
    if shift.break_minutes is None:
        return SHIFT.format(label=label, start=start, end=end)
    return SHIFT_BREAK.format(label=label, start=start, end=end, minutes=shift.break_minutes)


def _accounting_line(schedule: timesheet_api.ScheduleRead) -> str:
    if schedule.accounting is timesheet_api.ScheduleAccounting.SUMMARIZED:
        return SUMMARIZED_PERIOD.format(months=schedule.period_months)
    return ACCOUNTING_LABELS[schedule.accounting]


async def schedules_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    schedules = await timesheet_api.list_schedules()
    today = hotel_today(config)
    # Уволенный раньше сегодняшнего дня отеля — уже не «по графику сейчас».
    working = {
        employee.id
        for employee in await timesheet_api.list_employees()
        if employee.dismissed_on is None or employee.dismissed_on >= today
    }
    latest: dict[uuid.UUID, timesheet_api.AssignmentRead] = {}
    for assignment in await timesheet_api.list_assignments():
        if assignment.valid_from <= today and assignment.employee_id in working:
            latest[assignment.employee_id] = assignment
    counts: dict[uuid.UUID, int] = {}
    for assignment in latest.values():
        counts[assignment.schedule_id] = counts.get(assignment.schedule_id, 0) + 1
    return {
        "schedules": [
            {
                "id": str(schedule.id),
                "name": schedule.name,
                "kind": KIND_LABELS[schedule.kind],
                "accounting": _accounting_line(schedule),
                "holidays": HOLIDAYS_OFF if schedule.holidays_off else HOLIDAYS_ON,
                "days": [
                    _shift_line(_day_label(schedule, index), shift)
                    for index, shift in enumerate(schedule.days)
                ],
                "employees": EMPLOYEES_ON.format(count=counts.get(schedule.id, 0)),
            }
            for schedule in schedules
        ],
        "weekdays": WEEKDAYS,
        "kind_choices": [
            {"value": kind.value, "label": label} for kind, label in KIND_LABELS.items()
        ],
        "accounting_choices": [
            {"value": accounting.value, "label": label}
            for accounting, label in ACCOUNTING_LABELS.items()
        ],
        "period_choices": PERIOD_CHOICES,
        "max_cycle_days": timesheet_api.MAX_CYCLE_DAYS,
    }


async def reconcile_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """«Сверка»: какие формы показать — по источнику отметок отеля; итоги рисует ответ формы."""
    del staff
    return {
        "file_is_source": timesheet_api.file_is_source(),
        "month": hotel_today(config).strftime("%Y-%m"),
    }


_BUILDERS: Final = {
    TAB_WORKERS: workers_context,
    TAB_SCHEDULES: schedules_context,
    TAB_RECONCILE: reconcile_context,
}


async def page_context(staff: StaffContext, config: TenantConfig, tab: str) -> dict[str, Any]:
    """Общее страницы: шапка, вкладки, право править, адрес действий и данные вкладки."""
    builder = _BUILDERS.get(tab)
    return {
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "page_title": timesheet.NAV_TITLE,
        "page_sub": timesheet.PAGE_SUB,
        "tabs": tabs(staff, tab),
        "tab": tab,
        "can_edit": timesheet.can_edit(staff),
        "actions_endpoint": f"/staff/{staff.tenant_slug}/api/timesheet",
        "export_href": f"/staff/{staff.tenant_slug}/timesheet/export",
        "export_month": hotel_today(config).strftime("%Y-%m"),
        **(await builder(staff, config) if builder is not None else {}),
    }
