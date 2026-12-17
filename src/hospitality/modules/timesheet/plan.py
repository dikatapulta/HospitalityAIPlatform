"""План дня из графика: какая смена ждёт работника в дату (spec 0096 §4, §5 п. 2–3). Без БД.

Действует назначение с наибольшей датой «с» не позже дня. Смена `weekly` — по дню недели,
`cycle` — по номеру дня от первого дня цикла. Праздник из `TenantConfig.holidays` у графика
с `holidays_off` — выходной. Время смены — местное время отеля, переводится в UTC здесь.

Перерыв стоит посередине смены: так он делится между календарными днями и ночными часами
одинаково при любом пересчёте, а ушедший до середины смены перерыва не теряет.
"""

from __future__ import annotations

import bisect
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from hospitality.modules.timesheet.models import ScheduleKind
from hospitality.modules.timesheet.schemas import ShiftSpec
from hospitality.platform.timesheet_config import TimesheetConfig


@dataclass(frozen=True)
class PlannedShift:
    """Смена в UTC; перерыв — отрезок внутри неё (пустой, если перерыва нет)."""

    start: datetime
    end: datetime
    break_start: datetime
    break_end: datetime

    @property
    def net_seconds(self) -> float:
        return ((self.end - self.start) - (self.break_end - self.break_start)).total_seconds()


@dataclass(frozen=True)
class DayPlan:
    work_date: date
    # None — в этот день работнику не назначен график (или он не работает в отеле).
    schedule_id: uuid.UUID | None
    # None — по графику смены нет: выходной или праздник.
    shift: PlannedShift | None
    holiday: bool

    @property
    def rest_day(self) -> bool:
        return self.holiday or (self.schedule_id is not None and self.shift is None)


@dataclass(frozen=True)
class AssignedSchedule:
    """Назначение вместе с графиком — вход плана."""

    valid_from: date
    schedule_id: uuid.UUID
    kind: ScheduleKind
    days: tuple[ShiftSpec | None, ...]
    holidays_off: bool
    cycle_start: date | None


def local_midnight(day: date, zone: tzinfo) -> datetime:
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)


def default_break_minutes(duration: timedelta, rules: TimesheetConfig) -> int:
    """Перерыв по правилу отеля: `break_minutes` из отрезка длиннее `break_after_hours`."""
    return rules.break_minutes if duration > timedelta(hours=rules.break_after_hours) else 0


def centered_break(start: datetime, end: datetime, minutes: int) -> tuple[datetime, datetime]:
    length = timedelta(minutes=minutes)
    break_start = start + (end - start - length) / 2
    return break_start, break_start + length


def shift_for(assignment: AssignedSchedule, day: date) -> ShiftSpec | None:
    if assignment.kind is ScheduleKind.WEEKLY:
        return assignment.days[day.weekday()]
    first = assignment.cycle_start or assignment.valid_from
    return assignment.days[(day - first).days % len(assignment.days)]


def plan_days(
    assignments: Sequence[AssignedSchedule],
    dates: Iterable[date],
    *,
    zone: tzinfo,
    holidays: frozenset[date],
    rules: TimesheetConfig,
    employed_from: date | None = None,
    employed_to: date | None = None,
) -> dict[date, DayPlan]:
    """План на каждую дату; вне дат приёма и увольнения графика нет."""
    ordered = sorted(assignments, key=lambda item: item.valid_from)
    starts = [item.valid_from for item in ordered]
    plans: dict[date, DayPlan] = {}
    for day in dates:
        holiday = day in holidays
        index = bisect.bisect_right(starts, day) - 1
        employed = (employed_from is None or day >= employed_from) and (
            employed_to is None or day <= employed_to
        )
        if index < 0 or not employed:
            plans[day] = DayPlan(day, None, None, holiday)
            continue
        assignment = ordered[index]
        spec = shift_for(assignment, day)
        if spec is None or (holiday and assignment.holidays_off):
            plans[day] = DayPlan(day, assignment.schedule_id, None, holiday)
            continue
        plans[day] = DayPlan(
            day, assignment.schedule_id, planned_shift(spec, day, zone, rules), holiday
        )
    return plans


def planned_shift(spec: ShiftSpec, day: date, zone: tzinfo, rules: TimesheetConfig) -> PlannedShift:
    """Смена `spec` в день `day` по поясу отеля; у исправления «Другая смена» — тоже."""
    start = datetime.combine(day, spec.start, tzinfo=zone).astimezone(UTC)
    end_day = day if spec.end > spec.start else day + timedelta(days=1)
    end = datetime.combine(end_day, spec.end, tzinfo=zone).astimezone(UTC)
    minutes = (
        spec.break_minutes
        if spec.break_minutes is not None
        else default_break_minutes(end - start, rules)
    )
    break_start, break_end = centered_break(start, end, minutes)
    return PlannedShift(start, end, break_start, break_end)
