"""Журналы табеля в пересчёте дня: действующие исправления и закрытые месяцы (spec 0096 §6).

Действующие исправления дня — строки, покрывающие дату, после последнего «Вернуть расчёт по
отметкам» (`reset`); из них по каждому смыслу берётся последняя: время прихода и ухода или
«считать по графику» (последнее из двух), другая смена, код отсутствия, признанные
сверхурочные. Порядок строк — время записи, затем id.

Пересчёт применяет их так (`days.recalculate_in_session`):
- «Другая смена» заменяет смену плана в этот день; «Считать по графику» — сессия дня от начала
  до конца смены плана (после замены), без смены в этот день не действует;
- время прихода и ухода — сессия дня вместо отметок (`calc.calculate_days(manual=…)`);
- код отсутствия снимает «смена без отметок», признанные сверхурочные — «сверх графика»:
  решение принято. Остальные отклонения считает расчёт как обычно;
- день с действующим исправлением, которого расчёт не дал (нет графика и отметок), всё равно
  пишется — код отсутствия или сверхурочные должны быть видны.

Закрытый месяц — последняя строка его журнала `closed`; его дни пересчёт не трогает.
«Что изменено» строки журнала (`change_text`) — одна формулировка для карточки дня и листа
«Исправления» файла Excel.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.calc import DayResult, Interval
from hospitality.modules.timesheet.month_models import (
    CorrectionKind,
    PeriodStatus,
    TimesheetCorrection,
    TimesheetPeriod,
)
from hospitality.modules.timesheet.plan import DayPlan, planned_shift
from hospitality.modules.timesheet.schemas import Deviation, DeviationKind, ShiftSpec
from hospitality.platform.timesheet_config import TimesheetConfig


@dataclass(frozen=True)
class DayEffect:
    """Что действующие исправления меняют в дне; у дня без них эффекта нет вовсе."""

    manual: Interval | None = None
    as_scheduled: bool = False
    shift: ShiftSpec | None = None
    absence_code: str | None = None
    overtime_minutes: int | None = None


def month_of(day: date) -> date:
    return day.replace(day=1)


def duration_text(minutes: int) -> str:
    """«45 мин», «2 ч», «1 ч 30 мин»."""
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} мин"
    return f"{hours} ч {rest} мин" if rest else f"{hours} ч"


def change_text(row: TimesheetCorrection, zone: tzinfo) -> str:
    """«Что изменено» строки журнала: время — местное, по поясу отеля."""
    values = row.values

    def clock(raw: str) -> str:
        return f"{datetime.fromisoformat(raw).astimezone(zone):%H:%M}"

    match row.kind:
        case CorrectionKind.TIME:
            return f"Приход и уход: {clock(values['first_in'])}–{clock(values['last_out'])}"
        case CorrectionKind.ABSENCE:
            span = (
                ""
                if row.date_to == row.date_from
                else f", {row.date_from:%d.%m}–{row.date_to:%d.%m}"
            )
            return f"Причина отсутствия: {values['code']}{span}"
        case CorrectionKind.OVERTIME:
            return f"Признаны сверхурочные: {duration_text(int(values['minutes']))}"
        case CorrectionKind.AS_SCHEDULED:
            return "Считать по графику"
        case CorrectionKind.SHIFT:
            shift = ShiftSpec.model_validate(values["shift"])
            pause = "" if shift.break_minutes is None else f", перерыв {shift.break_minutes} мин"
            return f"Другая смена: {shift.start:%H:%M}–{shift.end:%H:%M}{pause}"
        case CorrectionKind.RESET:
            return "Возвращён расчёт по отметкам"


def ordered(rows: Iterable[TimesheetCorrection]) -> list[TimesheetCorrection]:
    return sorted(rows, key=lambda row: (row.created_at, str(row.id)))


def fold(rows: Iterable[TimesheetCorrection]) -> dict[tuple[uuid.UUID, date], DayEffect]:
    """Действующий эффект на каждый день работника, у которого он есть."""
    by_day: defaultdict[tuple[uuid.UUID, date], list[TimesheetCorrection]] = defaultdict(list)
    for row in ordered(rows):
        for offset in range((row.date_to - row.date_from).days + 1):
            by_day[(row.employee_id, row.date_from + timedelta(days=offset))].append(row)
    effects: dict[tuple[uuid.UUID, date], DayEffect] = {}
    for key, items in by_day.items():
        resets = [index for index, row in enumerate(items) if row.kind is CorrectionKind.RESET]
        active = items[resets[-1] + 1 :] if resets else items
        if not active:
            continue
        effect = DayEffect()
        for row in active:
            effect = _apply(effect, row)
        effects[key] = effect
    return effects


def _apply(effect: DayEffect, row: TimesheetCorrection) -> DayEffect:
    values = row.values
    match row.kind:
        case CorrectionKind.TIME:
            interval = (
                datetime.fromisoformat(values["first_in"]),
                datetime.fromisoformat(values["last_out"]),
            )
            return replace(effect, manual=interval, as_scheduled=False)
        case CorrectionKind.AS_SCHEDULED:
            return replace(effect, manual=None, as_scheduled=True)
        case CorrectionKind.SHIFT:
            return replace(effect, shift=ShiftSpec.model_validate(values["shift"]))
        case CorrectionKind.ABSENCE:
            return replace(effect, absence_code=str(values["code"]))
        case CorrectionKind.OVERTIME:
            return replace(effect, overtime_minutes=int(values["minutes"]))
        case CorrectionKind.RESET:  # отсечён в `fold`
            return effect


async def load_effects(
    session: AsyncSession, employee_ids: Collection[uuid.UUID], first: date, last: date
) -> dict[uuid.UUID, dict[date, DayEffect]]:
    """Эффекты работников на даты `first`…`last` (строки, задевающие период)."""
    rows = await session.scalars(
        select(TimesheetCorrection).where(
            TimesheetCorrection.employee_id.in_(employee_ids),
            TimesheetCorrection.date_from <= last,
            TimesheetCorrection.date_to >= first,
        )
    )
    found: defaultdict[uuid.UUID, dict[date, DayEffect]] = defaultdict(dict)
    for (employee_id, day), effect in fold(rows).items():
        found[employee_id][day] = effect
    return dict(found)


async def latest_periods(
    session: AsyncSession, first: date, last: date
) -> dict[date, TimesheetPeriod]:
    """Последняя строка журнала каждого месяца, задевающего `first`…`last`."""
    rows = await session.scalars(
        select(TimesheetPeriod)
        .where(TimesheetPeriod.month.between(month_of(first), month_of(last)))
        .order_by(TimesheetPeriod.created_at, TimesheetPeriod.id)
    )
    # Строк у месяца — по одной на закрытие и открытие: последняя по времени перезапишет.
    return {row.month: row for row in rows}


async def closed_months(session: AsyncSession, first: date, last: date) -> frozenset[date]:
    periods = await latest_periods(session, first, last)
    return frozenset(month for month, row in periods.items() if row.status is PeriodStatus.CLOSED)


def corrected_plans(
    plans: Mapping[date, DayPlan],
    effects: Mapping[date, DayEffect],
    *,
    zone: tzinfo,
    rules: TimesheetConfig,
) -> tuple[dict[date, DayPlan], dict[date, Interval]]:
    """План с заменёнными сменами и сессии исправленных дней для `calc.calculate_days`."""
    plans = dict(plans)
    manual: dict[date, Interval] = {}
    for day, effect in effects.items():
        plan = plans.get(day)
        if plan is None:
            continue
        if effect.shift is not None:
            plan = replace(plan, shift=planned_shift(effect.shift, day, zone, rules))
            plans[day] = plan
        if effect.manual is not None:
            manual[day] = effect.manual
        elif effect.as_scheduled and plan.shift is not None:
            manual[day] = (plan.shift.start, plan.shift.end)
    return plans, manual


def decided(result: DayResult, effect: DayEffect | None) -> tuple[Deviation, ...]:
    """Отклонения дня после решения человека: код отсутствия снимает «смену без отметок»,
    признанные сверхурочные — «сверх графика»."""
    if effect is None:
        return result.deviations
    dropped: set[DeviationKind] = set()
    if effect.absence_code is not None:
        dropped.add(DeviationKind.NO_PUNCHES)
    if effect.overtime_minutes is not None:
        dropped.add(DeviationKind.OVER_SCHEDULE)
    return tuple(item for item in result.deviations if item.kind not in dropped)


def bare_result(day: date, plan: DayPlan | None) -> DayResult:
    """День без отметок и смены — только чтобы записать код отсутствия или сверхурочные."""
    shift = plan.shift if plan is not None else None
    return DayResult(
        work_date=day,
        schedule_id=plan.schedule_id if plan is not None else None,
        shift_start=shift.start if shift is not None else None,
        shift_end=shift.end if shift is not None else None,
        rest_day=plan.rest_day if plan is not None else False,
        scheduled_minutes=0,
        first_in=None,
        last_out=None,
        worked_minutes=0,
        night_minutes=0,
        holiday_minutes=0,
        over_schedule_minutes=0,
        deviations=(),
    )
