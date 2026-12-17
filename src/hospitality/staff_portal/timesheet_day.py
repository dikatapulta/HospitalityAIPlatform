"""Карточка дня «Табеля» и форма «Исправить день» (spec 0096 §6; #1477).

Карточка — HTML-фрагмент панели справа (`templates/_timesheet_day.html`, канон панели заявки
в `queue.html`): график дня, отметки, расчёт, отклонения, журнал дня и — ведущему табель
в открытом месяце — форма исправления. Время — по поясу отеля. Данные — только через
`modules/timesheet/api.py`. Надписи — запись founder-review PR #1474 и запись этого PR.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Final

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.timesheet_config import OTHER_REASON, TimesheetCodes
from hospitality.staff_portal import timesheet, timesheet_month

SCHEDULE_LINE: Final = "График: {name}, {start}–{end}, перерыв {minutes} мин"
SCHEDULE_LINE_NO_BREAK: Final = "График: {name}, {start}–{end}"
REST_DAY: Final = "По графику выходной"
NO_SCHEDULE: Final = "График не назначен"
PUNCH: Final = "{time} · {terminal}"
NO_PUNCHES: Final = "Отметок нет"
CLOSED_NOTE: Final = "Месяц закрыт — день не исправляется."
JOURNAL_LINE: Final = "{when} · {who} · {change} · {reason}"

KIND_LABELS: Final = {
    timesheet_api.CorrectionKind.TIME: "Время прихода и ухода",
    timesheet_api.CorrectionKind.ABSENCE: "Причина отсутствия",
    timesheet_api.CorrectionKind.OVERTIME: "Признать сверхурочные",
    timesheet_api.CorrectionKind.AS_SCHEDULED: "Считать по графику",
    timesheet_api.CorrectionKind.SHIFT: "Другая смена в этот день",
    timesheet_api.CorrectionKind.RESET: "Вернуть расчёт по отметкам",
}
# Подписи кодов отсутствия — поля `TimesheetCodes` отеля; сами коды — его настройка.
ABSENCE_LABELS: Final = {
    "vacation": "отпуск",
    "sick_leave": "больничный",
    "business_trip": "командировка",
    "unpaid_leave": "отпуск без сохранения зарплаты",
    "unexplained_absence": "неявка по невыясненной причине",
    "truancy": "прогул",
    "childcare_leave": "отпуск по уходу за ребёнком",
    "internship": "стажировка (часы дня остаются)",
}


def absence_choices(codes: TimesheetCodes) -> list[dict[str, str]]:
    return [
        {"value": getattr(codes, field), "label": f"{getattr(codes, field)} — {label}"}
        for field, label in ABSENCE_LABELS.items()
    ]


def _clock(moment: datetime, config: TenantConfig) -> str:
    return f"{moment.astimezone(config.tzinfo):%H:%M}"


async def _schedule_line(day: timesheet_api.DayRead | None, config: TenantConfig) -> str:
    if day is None or day.schedule_id is None:
        return NO_SCHEDULE
    if day.shift_start is None or day.shift_end is None:
        return REST_DAY
    name = (await timesheet_api.get_schedule(day.schedule_id)).name
    start, end = _clock(day.shift_start, config), _clock(day.shift_end, config)
    pause = int((day.shift_end - day.shift_start).total_seconds() // 60) - day.scheduled_minutes
    if pause <= 0:
        return SCHEDULE_LINE_NO_BREAK.format(name=name, start=start, end=end)
    return SCHEDULE_LINE.format(name=name, start=start, end=end, minutes=pause)


def _figures(day: timesheet_api.DayRead | None) -> list[str]:
    if day is None:
        return []
    duration = timesheet_api.duration_text
    lines = [f"В табель: {duration(day.worked_minutes)}"]
    if day.night_minutes:
        lines.append(f"Ночных: {duration(day.night_minutes)}")
    if day.over_schedule_minutes:
        lines.append(f"Сверх графика: {duration(day.over_schedule_minutes)}")
    if day.overtime_minutes:
        lines.append(f"Сверхурочно: {duration(day.overtime_minutes)}")
    if day.absence_code:
        lines.append(f"Код дня: {day.absence_code}")
    return lines


async def day_context(
    staff: StaffContext, config: TenantConfig, employee_id: uuid.UUID, work_date: date
) -> dict[str, Any]:
    employee = await timesheet_api.get_employee(employee_id)
    found = await timesheet_api.list_days(work_date, work_date, employee_id=employee_id)
    day = found[0] if found else None
    state = await timesheet_api.month_state(work_date)
    names = await timesheet_month.member_names(staff)
    punches = await timesheet_api.day_punches(employee_id, work_date)
    journal = await timesheet_api.list_corrections(employee_id, work_date)
    weekday = timesheet_month.WEEKDAYS_SHORT[work_date.weekday()]
    can_correct = timesheet.can_edit(staff) and not state.closed
    return {
        "employee_id": str(employee_id),
        "work_date": work_date.isoformat(),
        "title": employee.full_name,
        "subtitle": f"{work_date:%d.%m.%Y}, {weekday} · таб. № {employee.personnel_number}",
        "schedule_line": await _schedule_line(day, config),
        "punches": [
            PUNCH.format(time=_clock(item.punched_at, config), terminal=item.terminal_key)
            for item in punches
        ],
        "no_punches": NO_PUNCHES,
        "figures": _figures(day),
        "pending": [
            timesheet_month.deviation_text(item)
            for item in (day.deviations if day else ())
            if item.kind in timesheet_api.BLOCKING_DEVIATIONS
        ],
        "info": [
            timesheet_month.deviation_text(item)
            for item in (day.deviations if day else ())
            if item.kind not in timesheet_api.BLOCKING_DEVIATIONS
        ],
        "journal": [
            {
                "line": JOURNAL_LINE.format(
                    when=f"{row.created_at.astimezone(config.tzinfo):%d.%m.%Y %H:%M}",
                    who=names.get(row.created_by_id, timesheet_month.NOBODY)
                    if row.created_by_id
                    else timesheet_month.NOBODY,
                    change=row.change,
                    reason=row.reason,
                ),
                "comment": row.comment,
            }
            for row in journal
        ],
        "closed_note": CLOSED_NOTE if state.closed else None,
        "can_correct": can_correct,
        "kinds": [{"value": kind.value, "label": label} for kind, label in KIND_LABELS.items()],
        "absence_codes": absence_choices(config.timesheet.codes),
        "reasons": list(config.timesheet.correction_reasons),
        "other_reason": OTHER_REASON,
        "max_comment": timesheet_api.MAX_COMMENT_CHARS,
    }
