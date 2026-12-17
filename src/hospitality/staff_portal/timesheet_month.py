"""Вкладки месяца «Табеля»: «Табель» и «Требует внимания» (spec 0096 §6; #1477).

«Табель» — строка на работника, столбцы — дни месяца и итоги «Дней» · «Часов» · «Ночных» ·
«Выходные и праздники» · «Сверхурочно»; в клетке часы или код, точка — «Ждёт решения»,
карандаш — «Исправлено вручную». Отбор — месяц, подразделение и «ФИО или табельный номер»
(обычная GET-форма). Над таблицей — состояние месяца, кнопки «Закрыть месяц» и «Открыть месяц
заново», журнал месяца и плашки. «Требует внимания» — дни месяца с отклонениями: сначала
ждущие решения, ниже — для сведения. Клетка и строка открывают карточку дня
(`timesheet_day.py`). Данные — только через `modules/timesheet/api.py`. Надписи — запись
founder-review PR #1474 и запись этого PR.
"""

from __future__ import annotations

import calendar
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Final

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform import staff_team
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.humanize import plural
from hospitality.staff_portal import memos_texts, timesheet, timesheet_views

MONTHS: Final = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)
WEEKDAYS_SHORT: Final = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
TRIAL_BANNER: Final = (
    "Пробный месяц: табель ведётся параллельно с прежним. Зарплату по нему не считают, "
    "пока не подписан акт сверки."
)
# Плашки терминалов (spec 0096 §8, #1481); ведут их проходы синхронизации воркера.
TERMINAL_SILENT: Final = (
    "Терминал «{name}» не отвечает с {since}. Отметки, сделанные на нём, придут, когда связь "
    "вернётся. Если терминал выключен, отметиться на нём нельзя — сообщите IT отеля."
)
TERMINAL_LOG_CLEARED: Final = (
    "{subject} очищен {since}. Отметки, которые не успели прийти, могли пропасть — сверьте эти "
    "дни с программой терминалов на вкладке «Сверка»."
)
TERMINAL_CLOCK_DRIFT: Final = (
    "Часы терминала «{name}» расходятся с сервером на {drift}. Время отметок с него сдвинуто "
    "на столько же — попросите IT отеля выставить время на терминале."
)
MONTH_OPEN: Final = "Месяц открыт"
MONTH_CLOSED: Final = "Месяц закрыт {date}, {who}"
CLOSE_CONFIRM: Final = (
    "Закрыть табель за {month}? После закрытия дни не пересчитываются и не исправляются. "
    "Открыть заново может только ведущий табель — с причиной, и это останется в журнале."
)
CLOSE_REFUSED: Final = "Сначала разберите {n} {days} на вкладке «Требует внимания»."
NOT_ENDED: Final = "Месяц ещё идёт — закрыть его можно после последнего дня."
JOURNAL_CLOSED: Final = "Закрыт {at}, {who}"
JOURNAL_OPENED: Final = "Открыт заново {at}, {who}: {reason}"
NOBODY: Final = "—"
# Тексты окна подтверждения, общие с записками; остальные ключи окна — только у записок.
CONFIRM_KEYS: Final = (
    "confirm_title",
    "confirm_device",
    "confirm_password",
    "confirm_failed",
    "expired",
    "password",
    "too_many_attempts",
    "failed",
)

DEVIATION_TEXTS: Final = {
    timesheet_api.DeviationKind.MISSING_OUT: "Нет отметки ухода",
    timesheet_api.DeviationKind.MISSING_IN: "Нет отметки прихода",
    timesheet_api.DeviationKind.NO_PUNCHES: "Смена по графику, отметок нет",
    timesheet_api.DeviationKind.SESSION_TOO_LONG: "Слишком длинная смена — проверьте отметки",
    timesheet_api.DeviationKind.NO_SCHEDULE: "График не назначен",
    timesheet_api.DeviationKind.LATE: "Опоздание {n} мин",
    timesheet_api.DeviationKind.EARLY_LEAVE: "Ранний уход {n} мин",
    timesheet_api.DeviationKind.OVER_SCHEDULE: (
        "Сверх графика {time} — решите, признавать ли сверхурочными"
    ),
    timesheet_api.DeviationKind.REST_DAY_PUNCHES: "Отметки в выходной",
}


@dataclass(frozen=True)
class MonthQuery:
    """Отбор вкладки: первое число месяца, подразделение ("" — все), строка поиска."""

    month: date
    department: str = ""
    search: str = ""


def month_title(month: date) -> str:
    return f"{MONTHS[month.month - 1]} {month.year}"


def month_last(month: date) -> date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def hours_text(minutes: int) -> str:
    """Часы клетки и итогов: «8», «7,5», «11,25» — до сотых, без лишних нулей."""
    text = f"{minutes / 60:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def deviation_text(item: timesheet_api.Deviation) -> str:
    template = DEVIATION_TEXTS[item.kind]
    minutes = item.minutes or 0
    return template.format(n=minutes, time=timesheet_api.duration_text(minutes))


def pending_banner(count: int) -> str:
    noun = plural(count, "день ждёт", "дня ждут", "дней ждут")
    return f"{count} {noun} решения — без них месяц не закрыть."


def _cell(day: timesheet_api.DayRead | None) -> dict[str, Any]:
    if day is None:
        return {"text": "", "pending": False, "corrected": False}
    if day.absence_code:
        text = day.absence_code
    elif day.worked_minutes:
        text = hours_text(day.worked_minutes)
    elif day.rest_day and day.shift_start is None:
        text = "В"
    else:
        text = ""
    return {"text": text, "pending": day.needs_decision, "corrected": day.corrected}


def _employed(employee: timesheet_api.EmployeeRead, first: date, last: date) -> bool:
    hired = employee.hired_on is None or employee.hired_on <= last
    return hired and (employee.dismissed_on is None or employee.dismissed_on >= first)


def _matches(employee: timesheet_api.EmployeeRead, query: MonthQuery) -> bool:
    if query.department and (employee.department or "") != query.department:
        return False
    needle = query.search.casefold()
    return not needle or needle in f"{employee.full_name} {employee.personnel_number}".casefold()


def _row(
    employee: timesheet_api.EmployeeRead,
    days: dict[date, timesheet_api.DayRead],
    dates: Sequence[date],
) -> dict[str, Any]:
    stored = list(days.values())
    return {
        "id": str(employee.id),
        "full_name": employee.full_name,
        "personnel_number": employee.personnel_number,
        "cells": [{"date": day.isoformat(), **_cell(days.get(day))} for day in dates],
        "totals": (
            str(sum(1 for day in stored if day.worked_minutes > 0)),
            hours_text(sum(day.worked_minutes for day in stored)),
            hours_text(sum(day.night_minutes for day in stored)),
            hours_text(sum(day.holiday_minutes for day in stored)),
            hours_text(sum(day.overtime_minutes for day in stored)),
        ),
    }


async def member_names(staff: StaffContext) -> dict[uuid.UUID, str]:
    return {
        member.user_id: member.display_name
        for member in await staff_team.list_tenant_members(staff.tenant_id)
    }


def _when(moment: datetime, config: TenantConfig) -> str:
    return f"{moment.astimezone(config.tzinfo):%d.%m.%Y %H:%M}"


def terminal_banner(notice: timesheet_api.TerminalNotice, config: TenantConfig) -> str:
    """Текст плашки о терминале; время — по поясу отеля."""
    since = _when(notice.since, config)
    if notice.kind is timesheet_api.NoticeKind.SILENT:
        return TERMINAL_SILENT.format(name=notice.terminal_name, since=since)
    if notice.kind is timesheet_api.NoticeKind.LOG_CLEARED:
        subject = (
            f"Журнал терминала «{notice.terminal_name}»"
            if notice.terminal_name
            else "Журнал терминалов"
        )
        return TERMINAL_LOG_CLEARED.format(subject=subject, since=since)
    drift = timesheet_api.drift_text(notice.drift_seconds or 0)
    return TERMINAL_CLOCK_DRIFT.format(name=notice.terminal_name, drift=drift)


async def _month_header(staff: StaffContext, config: TenantConfig, first: date) -> dict[str, Any]:
    """Состояние месяца, журнал, кнопки и плашки — общее у обеих вкладок месяца."""
    state = await timesheet_api.month_state(first)
    journal = await timesheet_api.month_journal(first)
    names = await member_names(staff)

    def who(user_id: uuid.UUID | None) -> str:
        return names.get(user_id, NOBODY) if user_id is not None else NOBODY

    status = (
        MONTH_CLOSED.format(
            date=f"{state.changed_at.astimezone(config.tzinfo):%d.%m.%Y}",
            who=who(state.changed_by_id),
        )
        if state.closed and state.changed_at is not None
        else MONTH_OPEN
    )
    unmapped = await timesheet_api.list_unmapped_clock_ids()
    keeper = timesheet.can_edit(staff)
    base = f"/staff/{staff.tenant_slug}/timesheet"
    months = f"/staff/{staff.tenant_slug}/api/timesheet/months"
    days_word = plural(state.pending_days, "день", "дня", "дней")
    return {
        "month_value": first.strftime("%Y-%m"),
        "month_title": month_title(first),
        "month_status": status,
        "month_closed": state.closed,
        "can_close": keeper and state.ended and not state.closed,
        "can_reopen": keeper and state.closed,
        "close_refused": (
            CLOSE_REFUSED.format(n=state.pending_days, days=days_word)
            if state.pending_days
            else None
        ),
        "not_ended": NOT_ENDED if keeper and not state.ended and not state.closed else None,
        "close_confirm": CLOSE_CONFIRM.format(month=month_title(first)),
        "month_journal": [
            JOURNAL_CLOSED.format(at=_when(entry.at, config), who=who(entry.actor_user_id))
            if entry.status is timesheet_api.PeriodStatus.CLOSED
            else JOURNAL_OPENED.format(
                at=_when(entry.at, config), who=who(entry.actor_user_id), reason=entry.reason
            )
            for entry in journal
        ],
        "trial_banner": TRIAL_BANNER if config.timesheet.trial else None,
        "pending_banner": pending_banner(state.pending_days) if state.pending_days else None,
        "unmapped_banner": (timesheet_views.unmapped_banner(len(unmapped)) if unmapped else None),
        "terminal_banners": [
            terminal_banner(notice, config)
            for notice in await timesheet_api.list_terminal_notices()
        ],
        "max_reopen_reason": timesheet_api.MAX_REOPEN_REASON_CHARS,
        "attention_href": f"{base}/attention",
        "workers_href": f"{base}/workers",
        "day_href": f"{base}/days",
        "months_endpoint": months,
        # Окно подтверждения закрытия — `_memo_confirm.html` и `memo_confirm.js` (канон окна).
        "memos_api": months,
        "confirm_messages": {key: memos_texts.MESSAGES[key] for key in CONFIRM_KEYS},
        "signature_href": "#",
    }


async def month_context(
    staff: StaffContext, config: TenantConfig, query: MonthQuery
) -> dict[str, Any]:
    first, last = query.month, month_last(query.month)
    employees = await timesheet_api.list_employees()
    stored = await timesheet_api.list_days(first, last)
    by_employee: dict[uuid.UUID, dict[date, timesheet_api.DayRead]] = {}
    for day in stored:
        by_employee.setdefault(day.employee_id, {})[day.work_date] = day
    shown = [
        employee
        for employee in employees
        if (employee.id in by_employee or _employed(employee, first, last))
        and _matches(employee, query)
    ]
    shown.sort(key=lambda item: (not item.department, item.department or "", item.full_name))
    dates = [first.replace(day=number) for number in range(1, last.day + 1)]
    return {
        **await _month_header(staff, config, first),
        "department": query.department,
        "search": query.search,
        "departments": sorted({item.department for item in employees if item.department}),
        "dates": [
            {
                "day": day.day,
                "weekday": WEEKDAYS_SHORT[day.weekday()],
                "weekend": day.weekday() >= 5,
            }
            for day in dates
        ],
        "rows": [_row(employee, by_employee.get(employee.id, {}), dates) for employee in shown],
        "export_month": first.strftime("%Y-%m"),
    }


async def attention_context(
    staff: StaffContext, config: TenantConfig, query: MonthQuery
) -> dict[str, Any]:
    first, last = query.month, month_last(query.month)
    names = {employee.id: employee for employee in await timesheet_api.list_employees()}
    pending: list[dict[str, Any]] = []
    info: list[dict[str, Any]] = []
    for day in await timesheet_api.list_days(first, last):
        if not day.deviations or day.employee_id not in names:
            continue
        employee = names[day.employee_id]
        item = {
            "employee_id": str(day.employee_id),
            "date": day.work_date.isoformat(),
            "day": f"{day.work_date:%d.%m}, {WEEKDAYS_SHORT[day.work_date.weekday()]}",
            "full_name": employee.full_name,
            "texts": [deviation_text(deviation) for deviation in day.deviations],
        }
        (pending if day.needs_decision else info).append(item)
    return {
        **await _month_header(staff, config, first),
        "pending": sorted(pending, key=_by_date_and_name),
        "info": sorted(info, key=_by_date_and_name),
    }


def _by_date_and_name(item: dict[str, Any]) -> tuple[str, str]:
    return item["date"], item["full_name"]
