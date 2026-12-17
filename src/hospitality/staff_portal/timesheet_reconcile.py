"""Итоги вкладки «Сверка» (spec 0096 §8; #1479): строки экрана по-русски для фрагмента
`_timesheet_result.html`, который `timesheet_files_api.py` отдаёт в ответ на файл.

Данные — из `modules/timesheet/api.py`; время отметок — по поясу отеля. Надписи из списка
15.12 — запись founder-review PR #1474, «Сверка»; новые — запись PR этой задачи.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Any, Final

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.humanize import plural
from hospitality.staff_portal.timesheet_views import shown_clock_number

REASON_LABELS: Final = {
    timesheet_api.TotalsReason.MANUAL_ERROR: "Ошибка ручного табеля",
    timesheet_api.TotalsReason.NO_PUNCHES: "Нет отметок",
    timesheet_api.TotalsReason.WRONG_SCHEDULE: "Не тот график",
    timesheet_api.TotalsReason.CALC_RULE: "Правило расчёта",
    timesheet_api.TotalsReason.OTHER: "Другое",
}
NO_REASON: Final = "Не выбрана"
CLOCK_SUMMARY: Final = (
    "Совпало {matched} · Есть в программе терминалов, нет у нас {program} · "
    "Есть у нас, нет в программе {ours}"
)
SIDE_LABELS: Final = {
    timesheet_api.ClockSide.PROGRAM_ONLY: "Есть в программе, нет у нас",
    timesheet_api.ClockSide.OURS_ONLY: "Есть у нас, нет в программе",
}
FILE_DAYS: Final = "Дни файла: {first} — {last}"
FILE_DAY: Final = "День файла: {day}"
NO_DISCREPANCIES: Final = "Расхождений нет."
TRUNCATED: Final = "Показаны первые {shown} из {total} расхождений."
NOT_MAPPED: Final = "Номер не сопоставлен"
LOADED: Final = "В файле {in_file} {noun}, новых — {added}. Дни табеля пересчитаны."
NOTHING_LOADED: Final = "В файле отметок нет."
MANUAL_SUMMARY: Final = "Работников в сверке: {total} · совпало {same} · расходится {differ}"
ALL_SAME: Final = "Итоги совпали у всех."
NOT_EMPLOYEE: Final = "{number} — нет среди работников табеля"
NOT_FOUND_BY_NAME: Final = "{name} — по ФИО не нашли работника табеля"
NOT_FOUND_HINT: Final = (
    "Кого не нашли по ФИО — поправьте ФИО в файле так, как в списке «Работники», "
    "и загрузите файл снова."
)
NOT_IN_FILE: Final = "нет в файле"
NO_COLUMN: Final = "—"

_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])", re.ASCII)
_FIRST_YEAR: Final = 2000
_LAST_YEAR: Final = 2100


def month_period(month: str) -> tuple[date, date] | None:
    """«2026-12» → первый и последний день месяца; не месяц — None."""
    match = _MONTH.fullmatch(month)
    if match is None or not _FIRST_YEAR <= int(match.group(1)) <= _LAST_YEAR:
        return None
    year, number = int(match.group(1)), int(match.group(2))
    first = date(year, number, 1)
    following = date(year + number // 12, number % 12 + 1, 1)
    return first, date.fromordinal(following.toordinal() - 1)


def _day(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def load_result(loaded: timesheet_api.PunchFileLoad) -> dict[str, Any]:
    if not loaded.in_file:
        return {"kind": "load", "summary": NOTHING_LOADED}
    noun = plural(loaded.in_file, "отметка", "отметки", "отметок")
    return {
        "kind": "load",
        "summary": LOADED.format(in_file=loaded.in_file, noun=noun, added=loaded.added),
    }


def clock_result(
    result: timesheet_api.ClockReconciliation,
    names: dict[uuid.UUID, str],
    config: TenantConfig,
) -> dict[str, Any]:
    """«Сверка с программой терминалов»: итог, дни файла и список расхождений."""
    zone = config.tzinfo
    if result.first_day is None or result.last_day is None:
        period = None
    elif result.first_day == result.last_day:
        period = FILE_DAY.format(day=_day(result.first_day))
    else:
        period = FILE_DAYS.format(first=_day(result.first_day), last=_day(result.last_day))
    total = result.program_only + result.ours_only
    shown = len(result.discrepancies)
    return {
        "kind": "clock",
        "summary": CLOCK_SUMMARY.format(
            matched=result.matched, program=result.program_only, ours=result.ours_only
        ),
        "period": period,
        "empty": NO_DISCREPANCIES if not total else None,
        "truncated": TRUNCATED.format(shown=shown, total=total) if shown < total else None,
        "rows": [
            {
                "moment": item.punched_at.astimezone(zone).strftime("%d.%m.%Y %H:%M:%S"),
                "number": shown_clock_number(item.clock_user_id),
                "employee": names.get(item.employee_id, NOT_MAPPED)
                if item.employee_id is not None
                else NOT_MAPPED,
                "side": SIDE_LABELS[item.side],
            }
            for item in result.discrepancies
        ],
    }


def _hours(minutes: int) -> str:
    return f"{minutes // 60}:{minutes % 60:02d}"


def _signed(value: int, text: str) -> str:
    sign = "+" if value > 0 else "−"
    return f"{sign}{text}"


def _difference(row: timesheet_api.ManualTotalsRow) -> str:
    """«Разница» — вручную минус по отметкам: «дней +1 · часов −1:30»; колонки нет — молчит."""
    if not row.in_file:
        return NOT_IN_FILE
    parts = []
    days = row.manual_days - row.days if row.manual_days is not None else 0
    if days:
        parts.append(f"дней {_signed(days, str(abs(days)))}")
    minutes = row.manual_minutes - row.minutes if row.manual_minutes is not None else 0
    if minutes:
        parts.append(f"часов {_signed(minutes, _hours(abs(minutes)))}")
    return " · ".join(parts)


def _employee(row: timesheet_api.ManualTotalsRow, names: dict[uuid.UUID, str]) -> str:
    if row.personnel_number is None:
        return NOT_FOUND_BY_NAME.format(name=row.full_name or "")
    if row.employee_id is not None and row.employee_id in names:
        return f"{names[row.employee_id]} · {row.personnel_number}"
    return NOT_EMPLOYEE.format(number=row.personnel_number)


def manual_result(
    rows: tuple[timesheet_api.ManualTotalsRow, ...],
    names: dict[uuid.UUID, str],
    month: str,
) -> dict[str, Any]:
    """«Сверка с ручным табелем»: итог и строки, где итоги расходятся, с выбором причины.

    Строке по ФИО без работника причину не выбрать — она хранится за табельным номером."""
    differing = [row for row in rows if row.differs]
    return {
        "kind": "manual",
        "summary": MANUAL_SUMMARY.format(
            total=len(rows), same=len(rows) - len(differing), differ=len(differing)
        ),
        "empty": ALL_SAME if not differing else None,
        "not_found": NOT_FOUND_HINT if any(row.personnel_number is None for row in rows) else None,
        "month": month,
        "reasons": [{"value": "", "label": NO_REASON}]
        + [{"value": reason.value, "label": label} for reason, label in REASON_LABELS.items()],
        "rows": [
            {
                "number": row.personnel_number or "",
                "employee": _employee(row, names),
                "days": f"{NO_COLUMN if row.manual_days is None else row.manual_days} / {row.days}",
                "hours": (
                    f"{NO_COLUMN if row.manual_minutes is None else _hours(row.manual_minutes)}"
                    f" / {_hours(row.minutes)}"
                ),
                "difference": _difference(row),
                "reason": row.reason.value if row.reason is not None else "",
            }
            for row in differing
        ],
    }
