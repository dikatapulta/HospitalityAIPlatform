"""Контрактные тесты порта источника отметок (R-7, ADR-007, spec 0096 §3, §10).

Канон — `tests/test_file_storage_port.py`: один набор на ВСЕ адаптеры порта. Порт только
читает, поэтому у адаптера в `ADAPTERS` есть и способ «записать отметку на терминал» —
у Fake это `publish`, у будущих — их симулятор. Новый адаптер — строкой в `ADAPTERS`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from hospitality.integrations.time_clock import FakeTimeClockAdapter, build_time_clock
from hospitality.shared.config import Settings
from hospitality.shared.ports.time_clock import (
    ClockBatch,
    ClockDirection,
    ClockPunch,
    PunchFileError,
    TerminalFailure,
    TimeClockPort,
)


@dataclass(frozen=True)
class Source:
    port: TimeClockPort
    record: Callable[[uuid.UUID, Iterable[ClockPunch]], None]


def _fake() -> Source:
    adapter = FakeTimeClockAdapter(batch_size=3)
    return Source(port=adapter, record=adapter.publish)


ADAPTERS: dict[str, Callable[[], Source]] = {"fake": _fake}

_HOTEL = uuid.UUID("11111111-2222-3333-4444-555555555555")
_OTHER = uuid.UUID("66666666-7777-8888-9999-000000000000")
_START = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


@pytest.fixture(params=sorted(ADAPTERS))
def source(request: pytest.FixtureRequest) -> Source:
    return ADAPTERS[request.param]()


def _punch(minutes: int, clock_user_id: str = "17", terminal: str = "entrance") -> ClockPunch:
    return ClockPunch(
        terminal_key=terminal,
        clock_user_id=clock_user_id,
        punched_at=_START + timedelta(minutes=minutes),
        direction=ClockDirection.IN,
    )


async def _drain(port: TimeClockPort, cursor: str | None) -> tuple[list[ClockPunch], str | None]:
    """Забрать всё после курсора, пачка за пачкой, как проход синхронизации."""
    collected: list[ClockPunch] = []
    while True:
        batch = await port.fetch_punches(_HOTEL, cursor=cursor)
        collected.extend(batch.punches)
        if not batch.punches:
            return collected, batch.cursor if batch.cursor is not None else cursor
        cursor = batch.cursor


async def test_empty_source_gives_empty_batch(source: Source) -> None:
    batch = await source.port.fetch_punches(_HOTEL, cursor=None)
    assert batch.punches == ()


async def test_cursor_gives_only_new_punches(source: Source) -> None:
    first = [_punch(minute) for minute in range(5)]
    source.record(_HOTEL, first)
    taken, cursor = await _drain(source.port, None)
    assert taken == first

    source.record(_HOTEL, [_punch(60), _punch(61, "18")])
    more, _ = await _drain(source.port, cursor)
    assert more == [_punch(60), _punch(61, "18")]


async def test_same_cursor_repeats_the_batch(source: Source) -> None:
    """P-8: проход, упавший до сохранения курсора, получит те же отметки снова."""
    source.record(_HOTEL, [_punch(0), _punch(1)])
    first = await source.port.fetch_punches(_HOTEL, cursor=None)
    again = await source.port.fetch_punches(_HOTEL, cursor=None)
    assert first == again
    assert first.punches


async def test_nothing_new_keeps_cursor_usable(source: Source) -> None:
    source.record(_HOTEL, [_punch(0)])
    _, cursor = await _drain(source.port, None)
    empty = await source.port.fetch_punches(_HOTEL, cursor=cursor)
    assert empty.punches == ()
    source.record(_HOTEL, [_punch(5)])
    after = await source.port.fetch_punches(_HOTEL, cursor=empty.cursor)
    assert after.punches == (_punch(5),)


async def test_foreign_cursor_is_rejected(source: Source) -> None:
    with pytest.raises(ValueError):
        await source.port.fetch_punches(_HOTEL, cursor="not-a-cursor-of-this-adapter")


async def test_hotels_are_isolated(source: Source) -> None:
    source.record(_HOTEL, [_punch(0)])
    other = await source.port.fetch_punches(_OTHER, cursor=None)
    assert other.punches == ()
    assert await source.port.terminal_states(_OTHER) == ()


async def test_check_reports_ready(source: Source) -> None:
    assert await source.port.check() is True


# --- Файл отметок -----------------------------------------------------------

_CSV = (
    "terminal,clock_user_id,punched_at,direction\n"
    "entrance,17,2026-12-01T09:00:00+06:00,in\n"
    "\n"
    "exit,17,2026-12-01T18:05:30+05:00,out\n"
    "entrance,0042,2026-12-01T03:00:00Z,\n"
)


async def test_punch_file_is_read_into_utc_punches(source: Source) -> None:
    punches = await source.port.read_punch_file(_HOTEL, _CSV.encode("utf-8-sig"))
    assert punches == (
        ClockPunch("entrance", "17", datetime(2026, 12, 1, 3, 0, tzinfo=UTC), ClockDirection.IN),
        ClockPunch("exit", "17", datetime(2026, 12, 1, 13, 5, 30, tzinfo=UTC), ClockDirection.OUT),
        ClockPunch("entrance", "0042", _START, ClockDirection.UNKNOWN),
    )
    assert (await source.port.fetch_punches(_HOTEL, cursor=None)).punches == ()


@pytest.mark.parametrize(
    ("content", "line"),
    [
        (b"", 1),
        (b"name,clock_user_id,punched_at,direction\n", 1),
        (b"terminal,clock_user_id,punched_at,direction\nentrance,17,2026-12-01 09:00,in\n", 2),
        (b"terminal,clock_user_id,punched_at,direction\nentrance,17,yesterday,in\n", 2),
        (
            b"terminal,clock_user_id,punched_at,direction\nentrance,17,2026-12-01T09:00Z,sideways\n",
            2,
        ),
        (b"terminal,clock_user_id,punched_at,direction\nentrance,17\n", 2),
        (
            b"terminal,clock_user_id,punched_at,direction\nentrance,"
            + b"9" * 25
            + b",2026-12-01T09:00Z,in\n",
            2,
        ),
        (b"\xff\xfe\x00broken", None),
    ],
)
async def test_unreadable_file_names_the_line(
    source: Source, content: bytes, line: int | None
) -> None:
    with pytest.raises(PunchFileError) as error:
        await source.port.read_punch_file(_HOTEL, content)
    assert error.value.line == line
    assert "9999" not in str(error.value)


# --- Отметка и пачка проверяют себя -------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"clock_user_id": ""},
        {"clock_user_id": " 17"},
        {"clock_user_id": "1" * 25},
        {"terminal_key": "t" * 33},
        {"punched_at": datetime(2026, 12, 1, 9, 0)},  # noqa: DTZ001 — наивное время и проверяем
        {"punched_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone(timedelta(hours=6)))},
        {"direction": "in"},
    ],
)
def test_punch_rejects_what_would_not_fit_the_columns(kwargs: dict[str, object]) -> None:
    fields: dict[str, object] = {
        "terminal_key": "entrance",
        "clock_user_id": "17",
        "punched_at": _START,
        "direction": ClockDirection.IN,
    } | kwargs
    with pytest.raises(ValueError):
        ClockPunch(**fields)  # type: ignore[arg-type]


def test_batch_cursor_length_is_bounded() -> None:
    with pytest.raises(ValueError):
        ClockBatch(punches=(), cursor="")
    with pytest.raises(ValueError):
        ClockBatch(punches=(), cursor="x" * 256)


# --- Свойства Fake сверх контракта ------------------------------------------


async def test_fake_terminal_state_follows_punches_and_failures() -> None:
    adapter = FakeTimeClockAdapter()
    adapter.add_terminal(_HOTEL, "entrance", "Служебный вход")
    adapter.publish(_HOTEL, [_punch(0), _punch(30), _punch(10)])
    adapter.fail_terminal(_HOTEL, "entrance", TerminalFailure.UNREACHABLE)
    (state,) = await adapter.terminal_states(_HOTEL)
    assert (state.responding, state.failure, state.last_punch_at) == (
        False,
        TerminalFailure.UNREACHABLE,
        _START + timedelta(minutes=30),
    )
    adapter.fail_terminal(_HOTEL, "entrance", None)
    (state,) = await adapter.terminal_states(_HOTEL)
    assert (state.responding, state.failure) == (True, None)


def test_build_time_clock_gives_fake_by_default() -> None:
    assert build_time_clock(Settings()).backend == "fake"
