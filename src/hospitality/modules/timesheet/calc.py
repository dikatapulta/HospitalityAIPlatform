"""Расчёт дня табеля из отметок и плана (spec 0096 §5). Чистая функция, без БД и часов.

1. Отметки по времени; повтор ближе `duplicate_seconds` к последней учтённой — одна отметка.
   Сессия — от отметки прихода: следующая отметка — уход, если она ближе `max_session_hours`;
   дальше сессию продолжают отметки ближе `session_gap_hours` к предыдущей (выход на перерыв
   и возврат), а разрыв от `session_gap_hours` начинает новую сессию. Пропущенный приход
   не сдвигает пары до выходных (#1573): сессию, начатую отметкой «выход», отметка «вход»
   не продолжает, а одиночный уход — «выход» или, без направления, отметка позже середины
   своей смены — не берёт в пару отметку другой смены или вне смен.
2. Сессия относится к смене, с которой пересекается больше всего; не пересекается — к ближайшей
   смене ближе `session_gap_hours`; иначе — к дню своей первой отметки, без смены.
3. Время смены: по графику, если у смены одна сессия и приход и уход в пределах допуска, иначе
   пересечение сессий со сменой. Перерыв вычитается там, где он стоит в плане. Время сессий
   вне смены — «сверх графика», в часы не идёт. Сессия без смены в выходной по графику идёт
   в часы целиком (с перерывом по правилу) и вся — в выходные и праздничные; в рабочий день —
   «сверх графика»; без графика — в часы и «график не назначен».
4. Часы делятся по календарным дням отеля: ночные (22:00–06:00, ТК ст. 76) и праздничные — части
   отработанных. Приход, уход, «сверх графика» и отклонения — у дня смены.

`now` задаёт, что уже случилось: смена без отметок — отклонение, только когда она кончилась;
нет прихода или ухода — только у закрытой сессии, к которой новая отметка уже не присоединится.
С теми же отметками, планом, правилами и `now` итог один и тот же при любом порядке отметок.
`manual` — исправленные дни (#1477): их сессии заменяет одна — приход и уход, названные
человеком; «слишком длинной» она не бывает.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Final

from hospitality.modules.timesheet.plan import (
    DayPlan,
    PlannedShift,
    centered_break,
    default_break_minutes,
    local_midnight,
)
from hospitality.modules.timesheet.schemas import BLOCKING_DEVIATIONS, Deviation, DeviationKind
from hospitality.platform.timesheet_config import TimesheetConfig
from hospitality.shared.ports.time_clock import ClockDirection

# Версия правил расчёта: меняется вместе с ними, чтобы было видно, чем посчитан день.
CALC_VERSION: Final = 2
# Ночное время — с 22 до 6 часов (ТК РК ст. 76 п. 1).
NIGHT_END: Final = time(6)
NIGHT_START: Final = time(22)

Interval = tuple[datetime, datetime]


@dataclass(frozen=True, order=True)
class PunchMark:
    at: datetime
    direction: ClockDirection


@dataclass(frozen=True)
class DayResult:
    work_date: date
    schedule_id: uuid.UUID | None
    shift_start: datetime | None
    shift_end: datetime | None
    rest_day: bool
    scheduled_minutes: int
    first_in: datetime | None
    last_out: datetime | None
    worked_minutes: int
    night_minutes: int
    holiday_minutes: int
    over_schedule_minutes: int
    deviations: tuple[Deviation, ...]

    @property
    def needs_decision(self) -> bool:
        return any(item.kind in BLOCKING_DEVIATIONS for item in self.deviations)


@dataclass(frozen=True)
class _Session:
    punches: tuple[PunchMark, ...]
    manual: bool = False

    def closed(self, now: datetime, rules: TimesheetConfig) -> bool:
        """К сессии уже не присоединится отметка: отметки ухода больше ждать нечего."""
        if len(self.punches) == 1:
            return now - self.start >= timedelta(hours=rules.max_session_hours)
        return now - self.end >= timedelta(hours=rules.session_gap_hours)

    @property
    def start(self) -> datetime:
        return self.punches[0].at

    @property
    def end(self) -> datetime:
        return self.punches[-1].at


@dataclass
class _Day:
    """Накопитель даты: свои сессии (у даты смены) и календарная доля часов."""

    sessions: list[_Session] = field(default_factory=list)
    over_seconds: float = 0.0
    deviations: list[Deviation] = field(default_factory=list)
    worked_seconds: float = 0.0
    night_seconds: float = 0.0
    holiday_seconds: float = 0.0


def calculate_days(
    plans: Mapping[date, DayPlan],
    punches: Iterable[PunchMark],
    rules: TimesheetConfig,
    *,
    zone: tzinfo,
    holidays: frozenset[date],
    now: datetime,
    dates: Sequence[date],
    manual: Mapping[date, Interval] | None = None,
) -> list[DayResult]:
    """Дни `dates`; `plans` — на них и на два дня по краям: сессии на границе ищут смену соседа."""
    days: defaultdict[date, _Day] = defaultdict(_Day)
    attached: defaultdict[date, list[_Session]] = defaultdict(list)
    loose: defaultdict[date, list[_Session]] = defaultdict(list)
    manual = manual or {}
    for session in _sessions(punches, plans, rules, zone):
        shift_date = _match_shift(session, plans, rules, zone)
        if (shift_date or _local_date(session.start, zone)) in manual:
            continue
        if shift_date is not None:
            attached[shift_date].append(session)
        else:
            loose[_local_date(session.start, zone)].append(session)
    for day, (start, end) in manual.items():
        marks = (PunchMark(start, ClockDirection.IN), PunchMark(end, ClockDirection.OUT))
        plan = plans.get(day)
        (attached if plan is not None and plan.shift else loose)[day].append(_Session(marks, True))
    for day, plan in plans.items():
        if plan.shift is not None:
            _shift_day(days, day, plan.shift, attached[day], rules, zone, holidays, now)
        for session in loose.get(day, ()):
            _loose_session(days, day, plan, session, rules, zone, holidays, now)
    return [
        result
        for day in dates
        if (result := _result(day, plans.get(day), days.get(day), rules)) is not None
    ]


def _sessions(
    punches: Iterable[PunchMark],
    plans: Mapping[date, DayPlan],
    rules: TimesheetConfig,
    zone: tzinfo,
) -> list[_Session]:
    duplicate = timedelta(seconds=rules.duplicate_seconds)
    kept: list[PunchMark] = []
    for punch in sorted(punches):
        if not kept or punch.at - kept[-1].at >= duplicate:
            kept.append(punch)
    sessions: list[list[PunchMark]] = []
    for punch in kept:
        current = sessions[-1] if sessions else None
        if current is not None and _continues(current, punch, plans, rules, zone):
            current.append(punch)
        else:
            sessions.append([punch])
    return [_Session(tuple(items)) for items in sessions]


def _continues(
    current: Sequence[PunchMark],
    punch: PunchMark,
    plans: Mapping[date, DayPlan],
    rules: TimesheetConfig,
    zone: tzinfo,
) -> bool:
    """Отметка продолжает сессию `current` (п. 1 шапки модуля)."""
    if current[0].direction is ClockDirection.OUT and punch.direction is ClockDirection.IN:
        return False
    if len(current) > 1:
        return punch.at - current[-1].at < timedelta(hours=rules.session_gap_hours)
    if punch.at - current[0].at >= timedelta(hours=rules.max_session_hours):
        return False
    own = _point_shift(current[0], plans, rules, zone)
    if own is None or _arrival(current[0], _midpoint(plans, own)):
        return True
    return _point_shift(punch, plans, rules, zone) == own


def _point_shift(
    punch: PunchMark, plans: Mapping[date, DayPlan], rules: TimesheetConfig, zone: tzinfo
) -> date | None:
    """Смена одной отметки — по тому же правилу, что и смена сессии (п. 2)."""
    return _match_shift(_Session((punch,)), plans, rules, zone)


def _midpoint(plans: Mapping[date, DayPlan], day: date) -> datetime | None:
    shift = plans[day].shift
    return shift.start + (shift.end - shift.start) / 2 if shift is not None else None


def _match_shift(
    session: _Session, plans: Mapping[date, DayPlan], rules: TimesheetConfig, zone: tzinfo
) -> date | None:
    """Смены ближе `session_gap_hours` начинаются не раньше чем за два дня до сессии."""
    first, last = _local_date(session.start, zone), _local_date(session.end, zone)
    candidates = [first + timedelta(days=offset) for offset in range(-2, (last - first).days + 2)]
    gap = timedelta(hours=rules.session_gap_hours)
    best: tuple[float, float, date] | None = None
    for day in candidates:
        plan = plans.get(day)
        shift = plan.shift if plan is not None else None
        if shift is None:
            continue
        overlap = _length(_intersect((session.start, session.end), (shift.start, shift.end)))
        distance = max(shift.start - session.end, session.start - shift.end, timedelta(0))
        if overlap <= 0 and distance >= gap:
            continue
        key = (-overlap, distance.total_seconds(), day)
        if best is None or key < best:
            best = key
    return best[2] if best is not None else None


def _shift_day(
    days: defaultdict[date, _Day],
    day: date,
    shift: PlannedShift,
    sessions: list[_Session],
    rules: TimesheetConfig,
    zone: tzinfo,
    holidays: frozenset[date],
    now: datetime,
) -> None:
    own = days[day]
    if not sessions:
        if shift.end <= now:
            own.deviations.append(Deviation(kind=DeviationKind.NO_PUNCHES))
        return
    own.sessions.extend(sessions)
    tolerance = timedelta(minutes=rules.tolerance_minutes)
    first, last = sessions[0].start, sessions[-1].end
    settled = sessions[-1].closed(now, rules)
    midpoint = shift.start + (shift.end - shift.start) / 2
    missing = [flag for item in sessions for flag in _missing(item, now, rules, midpoint)]
    own.deviations.extend(missing)
    _flag_long(own, sessions, rules)
    if sum(len(item.punches) for item in sessions) > 1:
        window = (shift.start, shift.end)
        inside = [part for item in sessions if (part := _intersect((item.start, item.end), window))]
        on_schedule = (
            rules.count_mode == "schedule"
            and not missing
            and len(sessions) == 1
            and first <= shift.start + tolerance
            and last >= shift.end - tolerance
        )
        pause = (shift.break_start, shift.break_end)
        _spread(days, _subtract([window] if on_schedule else inside, pause), zone, holidays, False)
        outside = sum((item.end - item.start).total_seconds() for item in sessions) - sum(
            _length(part) for part in inside
        )
        own.over_seconds += outside
    kinds = {item.kind for item in missing}
    if DeviationKind.MISSING_IN not in kinds and first > shift.start + tolerance:
        own.deviations.append(
            Deviation(kind=DeviationKind.LATE, minutes=_minutes(first - shift.start))
        )
    if settled and DeviationKind.MISSING_OUT not in kinds and last < shift.end - tolerance:
        own.deviations.append(
            Deviation(kind=DeviationKind.EARLY_LEAVE, minutes=_minutes(shift.end - last))
        )


def _loose_session(
    days: defaultdict[date, _Day],
    day: date,
    plan: DayPlan,
    session: _Session,
    rules: TimesheetConfig,
    zone: tzinfo,
    holidays: frozenset[date],
    now: datetime,
) -> None:
    """Сессия без смены: без графика, в выходной по графику или вдали от смены рабочего дня."""
    own = days[day]
    own.sessions.append(session)
    own.deviations.extend(_missing(session, now, rules, None))
    _flag_long(own, [session], rules)
    if plan.schedule_id is None:
        own.deviations.append(Deviation(kind=DeviationKind.NO_SCHEDULE))
    elif plan.shift is None:
        own.deviations.append(Deviation(kind=DeviationKind.REST_DAY_PUNCHES))
    else:
        own.over_seconds += (session.end - session.start).total_seconds()
        return
    if len(session.punches) < 2:
        return
    duration = session.end - session.start
    pause = centered_break(session.start, session.end, default_break_minutes(duration, rules))
    counted = _subtract([(session.start, session.end)], pause)
    _spread(days, counted, zone, holidays, plan.schedule_id is not None)


def _missing(
    session: _Session, now: datetime, rules: TimesheetConfig, midpoint: datetime | None
) -> list[Deviation]:
    """Нет прихода или ухода — у закрытой сессии; одиночная отметка — по направлению, а без
    него — приход, если она не позже середины смены (без смены — всегда приход)."""
    if not session.closed(now, rules):
        return []
    if len(session.punches) == 1:
        arrival = _arrival(session.punches[0], midpoint)
        return [Deviation(kind=DeviationKind.MISSING_OUT if arrival else DeviationKind.MISSING_IN)]
    found = []
    if session.punches[0].direction is ClockDirection.OUT:
        found.append(Deviation(kind=DeviationKind.MISSING_IN))
    if session.punches[-1].direction is ClockDirection.IN:
        found.append(Deviation(kind=DeviationKind.MISSING_OUT))
    return found


def _arrival(mark: PunchMark, midpoint: datetime | None) -> bool:
    """Одиночная отметка — приход: по направлению, а без него — не позже середины смены."""
    return mark.direction is ClockDirection.IN or (
        mark.direction is ClockDirection.UNKNOWN and (midpoint is None or mark.at <= midpoint)
    )


def _flag_long(own: _Day, sessions: Sequence[_Session], rules: TimesheetConfig) -> None:
    limit = timedelta(hours=rules.max_session_hours)
    if any(item.end - item.start >= limit and not item.manual for item in sessions):
        own.deviations.append(Deviation(kind=DeviationKind.SESSION_TOO_LONG))


def _spread(
    days: defaultdict[date, _Day],
    intervals: Iterable[Interval],
    zone: tzinfo,
    holidays: frozenset[date],
    forced_holiday: bool,
) -> None:
    """Разложить засчитанное время по календарным дням отеля: всего, ночные, праздничные."""
    for start, end in intervals:
        day = _local_date(start, zone)
        while start < end:
            midnight = local_midnight(day + timedelta(days=1), zone)
            piece = (start, min(end, midnight))
            seconds = _length(piece)
            target = days[day]
            target.worked_seconds += seconds
            target.night_seconds += _night_seconds(piece, day, zone)
            if forced_holiday or day in holidays:
                target.holiday_seconds += seconds
            start, day = piece[1], day + timedelta(days=1)


def _night_seconds(piece: Interval, day: date, zone: tzinfo) -> float:
    morning = (local_midnight(day, zone), _at(day, NIGHT_END, zone))
    evening = (_at(day, NIGHT_START, zone), local_midnight(day + timedelta(days=1), zone))
    return sum(_length(_intersect(piece, window)) for window in (morning, evening))


def _result(
    day: date, plan: DayPlan | None, own: _Day | None, rules: TimesheetConfig
) -> DayResult | None:
    if own is None and (plan is None or plan.schedule_id is None):
        return None
    own = own or _Day()
    shift = plan.shift if plan is not None else None
    unit = rules.rounding_minutes
    over = _round(own.over_seconds, unit)
    # Одно отклонение каждого вида на день: у двух сессий дня оно общее.
    found: dict[DeviationKind, Deviation] = {}
    for item in own.deviations:
        found.setdefault(item.kind, item)
    if over >= rules.min_over_schedule_minutes:
        found[DeviationKind.OVER_SCHEDULE] = Deviation(
            kind=DeviationKind.OVER_SCHEDULE, minutes=over
        )
    return DayResult(
        work_date=day,
        schedule_id=plan.schedule_id if plan is not None else None,
        shift_start=shift.start if shift is not None else None,
        shift_end=shift.end if shift is not None else None,
        rest_day=plan.rest_day if plan is not None else False,
        scheduled_minutes=_round(shift.net_seconds, unit) if shift is not None else 0,
        first_in=min((item.start for item in own.sessions), default=None),
        last_out=max((item.end for item in own.sessions), default=None),
        worked_minutes=_round(own.worked_seconds, unit),
        night_minutes=_round(own.night_seconds, unit),
        holiday_minutes=_round(own.holiday_seconds, unit),
        over_schedule_minutes=over,
        deviations=tuple(found[kind] for kind in DeviationKind if kind in found),
    )


def _intersect(first: Interval, second: Interval) -> Interval | None:
    start, end = max(first[0], second[0]), min(first[1], second[1])
    return (start, end) if start < end else None


def _subtract(intervals: Iterable[Interval], cut: Interval) -> list[Interval]:
    result: list[Interval] = []
    for start, end in intervals:
        if cut[0] >= cut[1] or _intersect((start, end), cut) is None:
            result.append((start, end))
            continue
        result.extend(part for part in ((start, cut[0]), (cut[1], end)) if part[0] < part[1])
    return result


def _length(interval: Interval | None) -> float:
    return (interval[1] - interval[0]).total_seconds() if interval is not None else 0.0


def _local_date(moment: datetime, zone: tzinfo) -> date:
    return moment.astimezone(zone).date()


def _at(day: date, moment: time, zone: tzinfo) -> datetime:
    return datetime.combine(day, moment, tzinfo=zone).astimezone(UTC)


def _round(seconds: float, unit_minutes: int) -> int:
    """До `rounding_minutes`, половина — вверх (spec 0096 §9: умолчание — до минуты)."""
    unit = unit_minutes * 60
    return int((seconds + unit / 2) // unit) * unit_minutes


def _minutes(delta: timedelta) -> int:
    return _round(delta.total_seconds(), 1)
