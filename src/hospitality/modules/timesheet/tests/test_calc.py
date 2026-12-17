"""Расчёт дня табеля без БД (spec 0096 §5, §10): таблица случаев и свойства.

Свойства — на случайных отметках с фиксированным зерном: тот же итог при любом порядке
отметок и при повторном расчёте.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from hospitality.modules.timesheet.calc import DayResult, PunchMark, calculate_days
from hospitality.modules.timesheet.models import ScheduleKind
from hospitality.modules.timesheet.plan import AssignedSchedule, plan_days
from hospitality.modules.timesheet.schemas import DeviationKind, ShiftSpec
from hospitality.platform.timesheet_config import TimesheetConfig
from hospitality.shared.ports.time_clock import ClockDirection

ZONE = ZoneInfo("Asia/Almaty")
SCHEDULE_ID = uuid.uuid4()
MONDAY = date(2026, 11, 2)
LATER = datetime(2027, 1, 1, tzinfo=UTC)
IN, OUT, ANY = ClockDirection.IN, ClockDirection.OUT, ClockDirection.UNKNOWN
DAY_SHIFT = ShiftSpec(start=time(9), end=time(18))
NIGHT_SHIFT = ShiftSpec(start=time(20), end=time(8))


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=ZONE).astimezone(UTC)


def weekly(*days: ShiftSpec | None, holidays_off: bool = True) -> AssignedSchedule:
    return AssignedSchedule(
        MONDAY - timedelta(days=7), SCHEDULE_ID, ScheduleKind.WEEKLY, days, holidays_off, None
    )


def cycle(*days: ShiftSpec | None, holidays_off: bool = False) -> AssignedSchedule:
    return AssignedSchedule(MONDAY, SCHEDULE_ID, ScheduleKind.CYCLE, days, holidays_off, MONDAY)


FIVE_DAYS = weekly(*(DAY_SHIFT,) * 5, None, None)
NIGHTS = cycle(NIGHT_SHIFT, None)


def calculate(
    punches: list[PunchMark],
    *,
    schedule: AssignedSchedule | None = FIVE_DAYS,
    days: int = 1,
    start: date = MONDAY,
    rules: TimesheetConfig | None = None,
    holidays: frozenset[date] = frozenset(),
    now: datetime = LATER,
) -> list[DayResult]:
    rules = rules or TimesheetConfig()
    dates = [start + timedelta(days=offset) for offset in range(days)]
    margin = [start + timedelta(days=offset) for offset in range(-2, days + 2)]
    plans = plan_days(
        [schedule] if schedule else [], margin, zone=ZONE, holidays=holidays, rules=rules
    )
    return calculate_days(plans, punches, rules, zone=ZONE, holidays=holidays, now=now, dates=dates)


def kinds(result: DayResult) -> list[DeviationKind]:
    return [item.kind for item in result.deviations]


def test_on_time_day_counts_shift_minus_break() -> None:
    [day] = calculate([PunchMark(at(MONDAY, 8, 52), IN), PunchMark(at(MONDAY, 18, 4), OUT)])
    assert (day.scheduled_minutes, day.worked_minutes, day.over_schedule_minutes) == (480, 480, 12)
    assert day.first_in == at(MONDAY, 8, 52) and day.last_out == at(MONDAY, 18, 4)
    assert day.deviations == () and not day.needs_decision and not day.rest_day


@pytest.mark.parametrize(
    ("arrival", "worked", "late"),
    [((9, 10), 480, None), ((9, 11), 469, 11)],
    ids=["tolerance-edge-is-on-schedule", "past-tolerance-is-fact"],
)
def test_tolerance_boundary(arrival: tuple[int, int], worked: int, late: int | None) -> None:
    [day] = calculate([PunchMark(at(MONDAY, *arrival), IN), PunchMark(at(MONDAY, 18), OUT)])
    assert day.worked_minutes == worked
    lateness = [item.minutes for item in day.deviations if item.kind is DeviationKind.LATE]
    assert lateness == ([late] if late else [])


def test_early_leave_counts_fact() -> None:
    [day] = calculate([PunchMark(at(MONDAY, 9), IN), PunchMark(at(MONDAY, 16), OUT)])
    assert day.worked_minutes == 360
    assert [(item.kind, item.minutes) for item in day.deviations] == [
        (DeviationKind.EARLY_LEAVE, 120)
    ]


def test_fact_mode_ignores_tolerance() -> None:
    rules = TimesheetConfig(count_mode="fact")
    [day] = calculate(
        [PunchMark(at(MONDAY, 9, 5), IN), PunchMark(at(MONDAY, 18), OUT)], rules=rules
    )
    assert day.worked_minutes == 475


def test_night_shift_splits_by_calendar_day() -> None:
    first, second = calculate(
        [PunchMark(at(MONDAY, 19, 55), IN), PunchMark(at(MONDAY + timedelta(days=1), 8), OUT)],
        schedule=NIGHTS,
        days=2,
    )
    # Смена 20:00–08:00, перерыв 60 минут посередине — 01:30–02:30.
    assert (first.worked_minutes, first.night_minutes, first.scheduled_minutes) == (240, 120, 660)
    assert (second.worked_minutes, second.night_minutes, second.scheduled_minutes) == (420, 300, 0)
    assert second.rest_day and second.holiday_minutes == 0 and second.first_in is None


def test_holiday_is_day_off_for_five_day_week_and_counts_when_worked() -> None:
    [day] = calculate(
        [PunchMark(at(MONDAY, 10), IN), PunchMark(at(MONDAY, 13), OUT)],
        holidays=frozenset({MONDAY}),
    )
    assert day.rest_day and day.scheduled_minutes == 0 and day.shift_start is None
    assert (day.worked_minutes, day.holiday_minutes) == (180, 180)
    assert kinds(day) == [DeviationKind.REST_DAY_PUNCHES] and not day.needs_decision


def test_night_into_holiday_counts_holiday_part_separately() -> None:
    holiday = MONDAY + timedelta(days=1)
    first, second = calculate(
        [PunchMark(at(MONDAY, 20), IN), PunchMark(at(holiday, 8), OUT)],
        schedule=NIGHTS,
        days=2,
        holidays=frozenset({holiday}),
    )
    assert (first.holiday_minutes, second.holiday_minutes) == (0, 420)
    assert (second.night_minutes, second.worked_minutes) == (300, 420)


def test_weekend_work_goes_to_weekend_minutes_with_break() -> None:
    saturday = MONDAY + timedelta(days=5)
    [day] = calculate(
        [PunchMark(at(saturday, 10), ANY), PunchMark(at(saturday, 16), ANY)], start=saturday
    )
    assert (day.worked_minutes, day.holiday_minutes) == (300, 300)
    assert day.rest_day and kinds(day) == [DeviationKind.REST_DAY_PUNCHES]


@pytest.mark.parametrize(
    ("shift", "worked"),
    [
        (ShiftSpec(start=time(9), end=time(13)), (240, 0)),
        (ShiftSpec(start=time(9), end=time(18), break_minutes=30), (510, 0)),
        # Сутки 08:00–08:00, перерыв 2 часа посередине — 19:00–21:00, в первый день.
        (ShiftSpec(start=time(8), end=time(8), break_minutes=120), (840, 480)),
    ],
    ids=["four-hours-no-break", "own-break", "day-long-shift"],
)
def test_break_rules(shift: ShiftSpec, worked: tuple[int, int]) -> None:
    end_day = MONDAY + timedelta(days=1) if shift.end <= shift.start else MONDAY
    first, second = calculate(
        [PunchMark(at(MONDAY, shift.start.hour), IN), PunchMark(at(end_day, shift.end.hour), OUT)],
        schedule=cycle(shift, None),
        rules=TimesheetConfig(max_session_hours=26),
        days=2,
    )
    assert (first.worked_minutes, second.worked_minutes) == worked
    assert first.deviations == () and second.deviations == ()


def test_lunch_exit_keeps_one_session() -> None:
    [day] = calculate(
        [
            PunchMark(at(MONDAY, 9), ANY),
            PunchMark(at(MONDAY, 13), ANY),
            PunchMark(at(MONDAY, 14), ANY),
            PunchMark(at(MONDAY, 18), ANY),
        ]
    )
    assert day.worked_minutes == 480 and day.deviations == ()


def test_repeated_punches_are_one() -> None:
    [day] = calculate(
        [
            PunchMark(at(MONDAY, 9), ANY),
            PunchMark(at(MONDAY, 9, 1), ANY),
            PunchMark(at(MONDAY, 18), ANY),
            PunchMark(at(MONDAY, 18) + timedelta(seconds=90), ANY),
        ]
    )
    assert day.worked_minutes == 480 and day.deviations == ()


@pytest.mark.parametrize(
    ("punch", "expected"),
    [
        (PunchMark(at(MONDAY, 8, 58), ANY), DeviationKind.MISSING_OUT),
        (PunchMark(at(MONDAY, 18, 2), ANY), DeviationKind.MISSING_IN),
        (PunchMark(at(MONDAY, 18, 2), IN), DeviationKind.MISSING_OUT),
        (PunchMark(at(MONDAY, 8, 58), OUT), DeviationKind.MISSING_IN),
    ],
    ids=["morning", "evening", "direction-in", "direction-out"],
)
def test_single_punch_waits_for_decision(punch: PunchMark, expected: DeviationKind) -> None:
    [day] = calculate([punch])
    assert expected in kinds(day) and day.needs_decision and day.worked_minutes == 0


def test_open_session_is_not_missing_yet() -> None:
    [day] = calculate([PunchMark(at(MONDAY, 9), IN)], now=at(MONDAY, 12))
    assert day.deviations == ()


def test_known_direction_reveals_missing_arrival() -> None:
    [day] = calculate([PunchMark(at(MONDAY, 13), OUT), PunchMark(at(MONDAY, 18), OUT)])
    assert kinds(day)[0] is DeviationKind.MISSING_IN and day.needs_decision


def test_shift_without_punches_waits_only_after_it_ended() -> None:
    [ended] = calculate([])
    assert kinds(ended) == [DeviationKind.NO_PUNCHES]
    [running] = calculate([], now=at(MONDAY, 17))
    assert running.deviations == () and running.scheduled_minutes == 480


def test_no_schedule_counts_fact_and_waits() -> None:
    [day] = calculate([PunchMark(at(MONDAY, 9), IN), PunchMark(at(MONDAY, 18), OUT)], schedule=None)
    assert day.worked_minutes == 480 and day.schedule_id is None
    assert kinds(day) == [DeviationKind.NO_SCHEDULE] and day.needs_decision


def test_day_without_schedule_and_punches_has_no_row() -> None:
    assert calculate([], schedule=None) == []


def test_too_long_session_waits() -> None:
    hours = (6, 10, 14, 18, 22)
    [day] = calculate([PunchMark(at(MONDAY, hour, 30), ANY) for hour in hours])
    assert kinds(day) == [DeviationKind.SESSION_TOO_LONG, DeviationKind.OVER_SCHEDULE]
    assert day.needs_decision


def test_punches_further_than_longest_session_are_two_sessions() -> None:
    """Уход позже `max_session_hours` после прихода — не пара: обе отметки ждут решения."""
    [day] = calculate([PunchMark(at(MONDAY, 6), ANY), PunchMark(at(MONDAY, 22, 30), ANY)])
    assert kinds(day)[:2] == [DeviationKind.MISSING_IN, DeviationKind.MISSING_OUT]


@pytest.mark.parametrize(("arrive", "leave"), [(ANY, ANY), (IN, OUT)], ids=["plan", "direction"])
def test_missed_arrival_does_not_shift_the_week(
    arrive: ClockDirection, leave: ClockDirection
) -> None:
    """Пятидневка 9–18: в понедельник только уход — пары со вторника на месте (#1573)."""
    punches = [PunchMark(at(MONDAY, 18, 2), leave)]
    for day in (MONDAY + timedelta(days=offset) for offset in range(1, 5)):
        punches += [PunchMark(at(day, 8, 55), arrive), PunchMark(at(day, 18, 3), leave)]
    monday, *rest = calculate(punches, days=5)
    assert monday.worked_minutes == 0 and kinds(monday) == [DeviationKind.MISSING_IN]
    assert [(day.worked_minutes, day.deviations) for day in rest] == [(480, ())] * 4


def test_missed_arrival_on_nights_does_not_shift_the_week() -> None:
    """Ночи 20–08 пять через два: в первую ночь только уход (#1573)."""
    punches = [PunchMark(at(MONDAY + timedelta(days=1), 8, 2), ANY)]
    for day in (MONDAY + timedelta(days=offset) for offset in range(1, 5)):
        evening, morning = at(day, 19, 55), at(day + timedelta(days=1), 8, 3)
        punches += [PunchMark(evening, ANY), PunchMark(morning, ANY)]
    nights = cycle(*(NIGHT_SHIFT,) * 5, None, None)
    results = calculate(punches, schedule=nights, days=6)
    assert [day.worked_minutes for day in results] == [0, 240, 660, 660, 660, 420]
    assert [day.needs_decision for day in results] == [True] + [False] * 5


def test_departure_without_arrival_does_not_take_next_arrival_without_schedule() -> None:
    """Без графика середины смены нет — пару разрывает направление отметок (#1573)."""
    tuesday = MONDAY + timedelta(days=1)
    first, second = calculate(
        [
            PunchMark(at(MONDAY, 18, 2), OUT),
            PunchMark(at(tuesday, 8, 55), IN),
            PunchMark(at(tuesday, 18, 3), OUT),
        ],
        schedule=None,
        days=2,
    )
    assert first.worked_minutes == 0 and DeviationKind.MISSING_IN in kinds(first)
    assert second.worked_minutes == 488 and kinds(second) == [DeviationKind.NO_SCHEDULE]


def test_late_arrival_after_middle_of_shift_still_pairs() -> None:
    """Отметка позже середины смены — уход только для отметки другой смены."""
    [day] = calculate([PunchMark(at(MONDAY, 14), ANY), PunchMark(at(MONDAY, 18), ANY)])
    assert day.worked_minutes == 240 and kinds(day) == [DeviationKind.LATE]


def test_over_schedule_is_informed_not_counted() -> None:
    [day] = calculate([PunchMark(at(MONDAY, 8), IN), PunchMark(at(MONDAY, 19, 30), OUT)])
    assert day.worked_minutes == 480 and day.over_schedule_minutes == 150
    assert [(item.kind, item.minutes) for item in day.deviations] == [
        (DeviationKind.OVER_SCHEDULE, 150)
    ]
    assert not day.needs_decision


def test_rounding_to_quarter_hour() -> None:
    rules = TimesheetConfig(rounding_minutes=15, count_mode="fact")
    [day] = calculate(
        [PunchMark(at(MONDAY, 9, 10), IN), PunchMark(at(MONDAY, 18), OUT)], rules=rules
    )
    assert day.worked_minutes == 465  # 470 минут — ближе к 7 ч 45 мин, чем к 8 ч


def test_week_of_shifts_follows_the_cycle() -> None:
    results = calculate([], schedule=cycle(DAY_SHIFT, DAY_SHIFT, None, None), days=8)
    assert [result.scheduled_minutes for result in results] == [480, 480, 0, 0] * 2


def _random_punches(seed: int) -> list[PunchMark]:
    generator = random.Random(seed)
    punches = []
    for offset in range(7):
        day = MONDAY + timedelta(days=offset)
        for _ in range(generator.randint(0, 5)):
            moment = at(day, 0) + timedelta(minutes=generator.randint(0, 24 * 60 - 1))
            punches.append(PunchMark(moment, generator.choice([IN, OUT, ANY])))
    return punches


@pytest.mark.parametrize("seed", range(25))
def test_order_of_punches_and_repeat_do_not_change_result(seed: int) -> None:
    punches = _random_punches(seed)
    for schedule in (FIVE_DAYS, NIGHTS, None):
        expected = calculate(punches, schedule=schedule, days=7)
        shuffled = punches[:]
        random.Random(seed + 1000).shuffle(shuffled)
        assert calculate(shuffled, schedule=schedule, days=7) == expected
        assert calculate(punches, schedule=schedule, days=7) == expected
        for result in expected:
            assert result.night_minutes <= result.worked_minutes
            assert result.holiday_minutes <= result.worked_minutes
