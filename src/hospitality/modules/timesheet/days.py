"""Дни табеля: пересчёт из отметок и графика, чтение и баланс (spec 0096 §4–§5).

Пересчёт — `calc.calculate_days` над отметками, графиком и правилами отеля; пишутся только
изменившиеся дни, лишние удаляются: повторный пересчёт тех же данных ничего не меняет (P-8).
Пересчёты одного отеля идут по очереди — транзакционный advisory-замок отеля берётся до чтения,
поэтому пересчёт видит отметки, закоммиченные соседом до него, и не затирает его итог старым.

Кто зовёт: пачка отметок (`sync.ingest_punches`) — дни вокруг новых отметок той же транзакцией;
проход синхронизации — последние семь дней у всех работников (смена кончилась без отметок, сессия
закрылась); сопоставление номера и назначение графика — дни работника; исправление дня и повторное
открытие месяца (#1477). Правила и праздники отеля применяются к дням, пересчитанным после их
смены; прошлый период — `recalculate_days`. Исправления человека входят в расчёт поверх отметок
(`journal.py`), дни закрытого месяца не пересчитываются и не удаляются.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.calc import CALC_VERSION, DayResult, PunchMark, calculate_days
from hospitality.modules.timesheet.journal import (
    DayEffect,
    bare_result,
    closed_months,
    corrected_plans,
    decided,
    load_effects,
    month_of,
)
from hospitality.modules.timesheet.models import (
    TimesheetClockId,
    TimesheetDay,
    TimesheetEmployee,
    TimesheetPunch,
    TimesheetSchedule,
    TimesheetScheduleAssignment,
)
from hospitality.modules.timesheet.plan import AssignedSchedule, local_midnight, plan_days
from hospitality.modules.timesheet.schemas import BLOCKING_DEVIATIONS, DayRead, ShiftSpec
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Отметок по краям диапазона: сессия на границе ищет свою смену у соседнего дня.
_PLAN_MARGIN_DAYS: Final = 2
_PUNCH_MARGIN_DAYS: Final = 3
# Проход синхронизации освежает столько последних дней у всех работников отеля.
SETTLE_DAYS: Final = 7
# Экран и файл показывают месяц; больше двух — ошибка вызывающего, а не запрос отеля.
MAX_LIST_DAYS: Final = 62
# Строк дня в одной вставке: ~20 параметров на строку, предел Postgres — 32 767.
_WRITE_CHUNK: Final = 500
_NUMBERS_CHUNK: Final = 10_000

_DAY_FIELDS: Final = (
    "schedule_id",
    "shift_start",
    "shift_end",
    "rest_day",
    "scheduled_minutes",
    "first_in",
    "last_out",
    "worked_minutes",
    "night_minutes",
    "holiday_minutes",
    "over_schedule_minutes",
    "overtime_minutes",
    "absence_code",
    "needs_decision",
    "corrected",
    "deviations",
    "calc_version",
)


async def hotel_config() -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, current_tenant_id())


async def today_local(config: TenantConfig | None = None) -> date:
    config = config or await hotel_config()
    return utc_now().astimezone(config.tzinfo).date()


async def recalculate_days(
    date_from: date, date_to: date, employee_ids: Collection[uuid.UUID] | None = None
) -> int:
    """Пересчитать дни отеля за период (после смены правил или праздников); вернуть число
    изменённых дней."""
    async with session_scope() as session:
        changed = await recalculate_in_session(session, employee_ids, date_from, date_to)
    logger.info("timesheet.days_recalculated", changed=changed)
    return changed


async def recalculate_in_session(
    session: AsyncSession,
    employee_ids: Collection[uuid.UUID] | None,
    date_from: date,
    date_to: date,
    *,
    config: TenantConfig | None = None,
    now: datetime | None = None,
) -> int:
    """Пересчитать дни в открытой транзакции тенанта; `employee_ids` None — все работники."""
    if date_to < date_from or (employee_ids is not None and not employee_ids):
        return 0
    config = config or await hotel_config()
    now = now or utc_now()
    await lock_days(session)
    closed = await closed_months(session, date_from, date_to)
    dates = [day for day in date_range(date_from, date_to) if month_of(day) not in closed]
    if not dates:
        return 0
    query = select(TimesheetEmployee)
    if employee_ids is not None:
        query = query.where(TimesheetEmployee.id.in_(employee_ids))
    employees = (await session.scalars(query)).all()
    if not employees:
        return 0
    ids = [employee.id for employee in employees]
    zone, holidays = config.tzinfo, frozenset(config.holidays)
    margin = timedelta(days=_PLAN_MARGIN_DAYS)
    plan_dates = date_range(date_from - margin, date_to + margin)
    assignments = await load_assignments(session, ids)
    effects = await load_effects(session, ids, plan_dates[0], plan_dates[-1])
    punches = await _punches(
        session,
        ids,
        local_midnight(date_from - timedelta(days=_PUNCH_MARGIN_DAYS), zone),
        local_midnight(date_to + timedelta(days=_PUNCH_MARGIN_DAYS), zone),
    )
    stored = await _stored_days(session, ids, dates)
    changed = 0
    for employee in employees:
        own = effects.get(employee.id, {})
        plans = plan_days(
            assignments.get(employee.id, []),
            plan_dates,
            zone=zone,
            holidays=holidays,
            rules=config.timesheet,
            employed_from=employee.hired_on,
            employed_to=employee.dismissed_on,
        )
        plans, manual = corrected_plans(plans, own, zone=zone, rules=config.timesheet)
        results = calculate_days(
            plans,
            punches.get(employee.id, []),
            config.timesheet,
            zone=zone,
            holidays=holidays,
            now=now,
            dates=dates,
            manual=manual,
        )
        fresh = {result.work_date: _values(result, own.get(result.work_date)) for result in results}
        for day in dates:
            if day in own and day not in fresh:
                fresh[day] = _values(bare_result(day, plans.get(day)), own[day])
        changed += await _write(session, employee.id, fresh, stored.get(employee.id, {}), now)
    return changed


async def lock_days(session: AsyncSession) -> None:
    """Транзакционный замок дней отеля: пересчёт, исправление и закрытие месяца — по очереди."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"timesheet_days:{current_tenant_id()}"},
    )


async def recalculate_for_punches(
    session: AsyncSession,
    punches: Sequence[tuple[str, datetime]],
    config: TenantConfig,
) -> int:
    """Дни вокруг новых отметок (номер в терминале, время) — у сопоставленных работников."""
    if not punches:
        return 0
    numbers = sorted({number for number, _ in punches})
    employee_ids: set[uuid.UUID] = set()
    # Кусками: число параметров запроса у asyncpg ограничено (32 767).
    for start in range(0, len(numbers), _NUMBERS_CHUNK):
        rows = await session.execute(
            select(TimesheetClockId.employee_id).where(
                TimesheetClockId.clock_user_id.in_(numbers[start : start + _NUMBERS_CHUNK]),
                TimesheetClockId.employee_id.is_not(None),
            )
        )
        employee_ids.update(employee_id for (employee_id,) in rows if employee_id is not None)
    zone = config.tzinfo
    local_dates = [moment.astimezone(zone).date() for _, moment in punches]
    return await recalculate_in_session(
        session,
        employee_ids,
        min(local_dates) - timedelta(days=1),
        min(max(local_dates) + timedelta(days=1), await today_local(config)),
        config=config,
    )


async def recalculate_number(
    session: AsyncSession, clock_user_id: str, employee_id: uuid.UUID
) -> int:
    """Дни работника за весь срок отметок номера — после сопоставления или его снятия."""
    first, last = (
        await session.execute(
            select(func.min(TimesheetPunch.punched_at), func.max(TimesheetPunch.punched_at)).where(
                TimesheetPunch.clock_user_id == clock_user_id
            )
        )
    ).one()
    if first is None or last is None:
        return 0
    config = await hotel_config()
    zone = config.tzinfo
    return await recalculate_in_session(
        session,
        [employee_id],
        first.astimezone(zone).date() - timedelta(days=1),
        min(last.astimezone(zone).date() + timedelta(days=1), await today_local(config)),
        config=config,
    )


async def settle_recent_days(session: AsyncSession, config: TenantConfig) -> int:
    """Последние `SETTLE_DAYS` дней у всех: смена кончилась без отметок, сессия закрылась без
    ухода. Неделя, а не два дня: простой воркера до недели не теряет смен без отметок."""
    today = await today_local(config)
    return await recalculate_in_session(
        session, None, today - timedelta(days=SETTLE_DAYS - 1), today, config=config
    )


async def list_days(
    date_from: date, date_to: date, *, employee_id: uuid.UUID | None = None
) -> list[DayRead]:
    """Дни отеля за период (не длиннее `MAX_LIST_DAYS`) по дате и работнику."""
    if date_to < date_from or (date_to - date_from).days >= MAX_LIST_DAYS:
        raise ValueError(f"period is 1..{MAX_LIST_DAYS} days")
    query = select(TimesheetDay).where(TimesheetDay.work_date.between(date_from, date_to))
    if employee_id is not None:
        query = query.where(TimesheetDay.employee_id == employee_id)
    async with session_scope() as session:
        rows = await session.scalars(
            query.order_by(TimesheetDay.work_date, TimesheetDay.employee_id)
        )
        return [DayRead.model_validate(row) for row in rows]


def date_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


async def load_assignments(
    session: AsyncSession, employee_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[AssignedSchedule]]:
    rows = await session.execute(
        select(TimesheetScheduleAssignment, TimesheetSchedule)
        .join(TimesheetSchedule, TimesheetSchedule.id == TimesheetScheduleAssignment.schedule_id)
        .where(TimesheetScheduleAssignment.employee_id.in_(employee_ids))
    )
    found: defaultdict[uuid.UUID, list[AssignedSchedule]] = defaultdict(list)
    for assignment, schedule in rows:
        found[assignment.employee_id].append(
            AssignedSchedule(
                valid_from=assignment.valid_from,
                schedule_id=schedule.id,
                kind=schedule.kind,
                days=tuple(
                    ShiftSpec.model_validate(day) if day is not None else None
                    for day in schedule.days
                ),
                holidays_off=schedule.holidays_off,
                cycle_start=assignment.cycle_start,
            )
        )
    return dict(found)


async def _punches(
    session: AsyncSession, employee_ids: Collection[uuid.UUID], since: datetime, until: datetime
) -> dict[uuid.UUID, list[PunchMark]]:
    rows = await session.execute(
        select(TimesheetClockId.employee_id, TimesheetPunch.punched_at, TimesheetPunch.direction)
        .join(TimesheetClockId, TimesheetClockId.clock_user_id == TimesheetPunch.clock_user_id)
        .where(
            TimesheetClockId.employee_id.in_(employee_ids),
            TimesheetPunch.punched_at >= since,
            TimesheetPunch.punched_at < until,
        )
    )
    found: defaultdict[uuid.UUID, list[PunchMark]] = defaultdict(list)
    for employee_id, moment, direction in rows:
        if employee_id is not None:  # «не работник» отобран запросом; ветка — для типов
            found[employee_id].append(PunchMark(moment, direction))
    return dict(found)


async def _stored_days(
    session: AsyncSession, employee_ids: Collection[uuid.UUID], dates: Sequence[date]
) -> dict[uuid.UUID, dict[date, dict[str, Any]]]:
    """Записанные дни на `dates` (только открытые месяцы: дни закрытого не трогаются)."""
    rows = await session.scalars(
        select(TimesheetDay).where(
            TimesheetDay.employee_id.in_(employee_ids),
            TimesheetDay.work_date.in_(dates),
        )
    )
    found: defaultdict[uuid.UUID, dict[date, dict[str, Any]]] = defaultdict(dict)
    for row in rows:
        found[row.employee_id][row.work_date] = {name: getattr(row, name) for name in _DAY_FIELDS}
    return dict(found)


def _values(result: DayResult, effect: DayEffect | None) -> dict[str, Any]:
    deviations = decided(result, effect)
    return {
        "schedule_id": result.schedule_id,
        "shift_start": result.shift_start,
        "shift_end": result.shift_end,
        "rest_day": result.rest_day,
        "scheduled_minutes": result.scheduled_minutes,
        "first_in": result.first_in,
        "last_out": result.last_out,
        "worked_minutes": result.worked_minutes,
        "night_minutes": result.night_minutes,
        "holiday_minutes": result.holiday_minutes,
        "over_schedule_minutes": result.over_schedule_minutes,
        # Признанные сверхурочные и код отсутствия ставит только исправление, не отметки.
        "overtime_minutes": (effect.overtime_minutes or 0) if effect else 0,
        "absence_code": effect.absence_code if effect else None,
        "needs_decision": any(item.kind in BLOCKING_DEVIATIONS for item in deviations),
        "corrected": effect is not None,
        "deviations": [item.model_dump(mode="json") for item in deviations],
        "calc_version": CALC_VERSION,
    }


async def _write(
    session: AsyncSession,
    employee_id: uuid.UUID,
    fresh: dict[date, dict[str, Any]],
    stored: dict[date, dict[str, Any]],
    now: datetime,
) -> int:
    rows = [
        {
            "id": uuid.uuid4(),
            "tenant_id": current_tenant_id(),
            "employee_id": employee_id,
            "work_date": day,
            "calculated_at": now,
            **values,
        }
        for day, values in fresh.items()
        if stored.get(day) != values
    ]
    for offset in range(0, len(rows), _WRITE_CHUNK):
        statement = insert(TimesheetDay).values(rows[offset : offset + _WRITE_CHUNK])
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["tenant_id", "employee_id", "work_date"],
                set_={name: statement.excluded[name] for name in (*_DAY_FIELDS, "calculated_at")},
            )
        )
    gone = [day for day in stored if day not in fresh]
    if gone:
        await session.execute(
            delete(TimesheetDay).where(
                TimesheetDay.employee_id == employee_id, TimesheetDay.work_date.in_(gone)
            )
        )
    return len(rows) + len(gone)
