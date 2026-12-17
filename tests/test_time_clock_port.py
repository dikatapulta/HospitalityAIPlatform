"""Контрактные тесты порта источника отметок (R-7, ADR-007, spec 0096 §3, §10).

Канон — `tests/test_file_storage_port.py`: один набор на ВСЕ адаптеры порта. Порт только
читает, поэтому у адаптера в `ADAPTERS` есть и способ «записать отметку на терминал» —
у Fake это `publish`, у будущих — их симулятор; у адаптера без журнала (`punch_file`) его
нет, и тесты журнала он пропускает. Файл отметок адаптер умеет «написать» сам — в своём
формате (`write_file`), а `broken_file` — его файл, где строка 3 не разобрана, а в ней
номер 999999. Новый адаптер — строкой в `ADAPTERS`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from hospitality.integrations.time_clock import (
    FakeTimeClockAdapter,
    PunchFileTimeClockAdapter,
    build_time_clock,
)
from hospitality.shared.config import Settings
from hospitality.shared.ports.time_clock import (
    ClockBatch,
    ClockDirection,
    ClockPunch,
    PunchFileError,
    PunchFileProblem,
    PunchWindow,
    TerminalFailure,
    TimeClockPort,
    UnknownCursorError,
)

_ZONE = ZoneInfo("Asia/Almaty")


@dataclass(frozen=True)
class Source:
    port: TimeClockPort
    record: Callable[[uuid.UUID, Iterable[ClockPunch]], None] | None
    write_file: Callable[[Sequence[ClockPunch]], bytes]
    broken_file: bytes


def _fake_file(punches: Sequence[ClockPunch]) -> bytes:
    lines = ["terminal,clock_user_id,punched_at,direction"] + [
        f"{p.terminal_key},{p.clock_user_id},{p.punched_at.isoformat()},{p.direction}"
        for p in punches
    ]
    return "\n".join(lines).encode()


def _fake() -> Source:
    adapter = FakeTimeClockAdapter(batch_size=3)
    return Source(
        port=adapter,
        record=adapter.publish,
        write_file=_fake_file,
        broken_file=(
            b"terminal,clock_user_id,punched_at,direction\n"
            b"entrance,17,2026-12-01T09:00Z,in\n"
            b"entrance,999999,yesterday,in\n"
        ),
    )


_STATES = {ClockDirection.IN: "Check In", ClockDirection.OUT: "Check Out"}


def _contractor_file(punches: Sequence[ClockPunch]) -> bytes:
    """Выгрузка, как у программы подрядчика: имена рядом с номером, время — местное."""
    lines = ["Personnel ID;First Name;Last Name;Department;Date;Time;Punch State;Device Name"]
    for punch in punches:
        local = punch.punched_at.astimezone(_ZONE)
        lines.append(
            f"{punch.clock_user_id};Айгерим;Сериккызы;Хозяйственная служба;"
            f"{local:%d.%m.%Y};{local:%H:%M:%S};{_STATES.get(punch.direction, '')};"
            f"{punch.terminal_key}"
        )
    return "\r\n".join(lines).encode("utf-8-sig")


def _punch_file() -> Source:
    return Source(
        port=PunchFileTimeClockAdapter(),
        record=None,
        write_file=_contractor_file,
        broken_file=(
            "Personnel ID;Name;Punch Time\n17;Айгерим;2026-12-01 09:00:00\n999999;Данияр;вчера\n"
        ).encode(),
    )


ADAPTERS: dict[str, Callable[[], Source]] = {"fake": _fake, "punch_file": _punch_file}

_HOTEL = uuid.UUID("11111111-2222-3333-4444-555555555555")
_OTHER = uuid.UUID("66666666-7777-8888-9999-000000000000")
_START = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


@pytest.fixture(params=sorted(ADAPTERS))
def source(request: pytest.FixtureRequest) -> Source:
    return ADAPTERS[request.param]()


def _record(source: Source) -> Callable[[uuid.UUID, Iterable[ClockPunch]], None]:
    if source.record is None:
        pytest.skip("адаптер без журнала: fetch_punches всегда пуст")
    return source.record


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
    record = _record(source)
    first = [_punch(minute) for minute in range(5)]
    record(_HOTEL, first)
    taken, cursor = await _drain(source.port, None)
    assert taken == first

    record(_HOTEL, [_punch(60), _punch(61, "18")])
    more, _ = await _drain(source.port, cursor)
    assert more == [_punch(60), _punch(61, "18")]


async def test_same_cursor_repeats_the_batch(source: Source) -> None:
    """P-8: проход, упавший до сохранения курсора, получит те же отметки снова."""
    _record(source)(_HOTEL, [_punch(0), _punch(1)])
    first = await source.port.fetch_punches(_HOTEL, cursor=None)
    again = await source.port.fetch_punches(_HOTEL, cursor=None)
    assert first == again
    assert first.punches


async def test_nothing_new_keeps_cursor_usable(source: Source) -> None:
    record = _record(source)
    record(_HOTEL, [_punch(0)])
    _, cursor = await _drain(source.port, None)
    empty = await source.port.fetch_punches(_HOTEL, cursor=cursor)
    assert empty.punches == ()
    record(_HOTEL, [_punch(5)])
    after = await source.port.fetch_punches(_HOTEL, cursor=empty.cursor)
    assert after.punches == (_punch(5),)


async def test_foreign_cursor_is_rejected(source: Source) -> None:
    _record(source)
    with pytest.raises(UnknownCursorError):
        await source.port.fetch_punches(_HOTEL, cursor="not-a-cursor-of-this-adapter")


async def test_hotels_are_isolated(source: Source) -> None:
    _record(source)(_HOTEL, [_punch(0)])
    other = await source.port.fetch_punches(_OTHER, cursor=None)
    assert other.punches == ()
    assert await source.port.terminal_states(_OTHER) == ()


async def test_check_reports_ready(source: Source) -> None:
    assert await source.port.check() is True


# --- Файл отметок -----------------------------------------------------------


async def test_punch_file_round_trip(source: Source) -> None:
    """Отметки, записанные файлом адаптера, читаются обратно теми же — время в UTC."""
    punches = (
        ClockPunch("entrance", "17", _START, ClockDirection.IN),
        ClockPunch("exit", "17", _START + timedelta(hours=9, seconds=30), ClockDirection.OUT),
        ClockPunch("entrance", "0042", _START + timedelta(days=1), ClockDirection.UNKNOWN),
    )
    read = await source.port.read_punch_file(_HOTEL, source.write_file(punches), zone=_ZONE)
    assert read == punches


async def test_reading_a_file_records_nothing(source: Source) -> None:
    await source.port.read_punch_file(_HOTEL, source.write_file([_punch(0)]), zone=_ZONE)
    assert (await source.port.fetch_punches(_HOTEL, cursor=None)).punches == ()


async def test_unreadable_row_is_named_without_its_content(source: Source) -> None:
    with pytest.raises(PunchFileError) as error:
        await source.port.read_punch_file(_HOTEL, source.broken_file, zone=_ZONE)
    assert (error.value.line, error.value.problem) == (3, PunchFileProblem.TIME)
    assert "999999" not in str(error.value)


async def test_empty_file_is_rejected(source: Source) -> None:
    with pytest.raises(PunchFileError):
        await source.port.read_punch_file(_HOTEL, b"", zone=_ZONE)


async def test_punch_outside_the_window_names_its_line(source: Source) -> None:
    """Отметка вне окна вызывающего — `TIME` с номером её строки (sec#54): опечатка в годе
    не попадает в табель. Без окна файл читается как есть."""
    window = PunchWindow(_START - timedelta(days=1), _START + timedelta(days=1))
    inside = (_punch(0), _punch(60))
    read = await source.port.read_punch_file(
        _HOTEL, source.write_file(inside), zone=_ZONE, window=window
    )
    assert read == inside
    typo = ClockPunch("entrance", "17", _START - timedelta(days=20 * 365), ClockDirection.IN)
    for outside in (typo, _punch(3 * 24 * 60)):
        content = source.write_file([_punch(0), outside])
        with pytest.raises(PunchFileError) as error:
            await source.port.read_punch_file(_HOTEL, content, zone=_ZONE, window=window)
        assert (error.value.line, error.value.problem) == (3, PunchFileProblem.TIME)
        assert len(await source.port.read_punch_file(_HOTEL, content, zone=_ZONE)) == 2


def test_window_around_now_is_four_hundred_days_back_and_a_day_ahead() -> None:
    window = PunchWindow.around(_START)
    assert _START - timedelta(days=400) in window
    assert _START - timedelta(days=401) not in window
    assert _START + timedelta(hours=24) in window
    assert _START + timedelta(hours=25) not in window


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

_CSV = (
    "terminal,clock_user_id,punched_at,direction\n"
    "entrance,17,2026-12-01T09:00:00+06:00,in\n"
    "\n"
    "exit,17,2026-12-01T18:05:30+05:00,out\n"
    "entrance,0042,2026-12-01T03:00:00Z,\n"
)


async def test_fake_file_is_read_into_utc_punches() -> None:
    punches = await FakeTimeClockAdapter().read_punch_file(
        _HOTEL, _CSV.encode("utf-8-sig"), zone=_ZONE
    )
    assert punches == (
        ClockPunch("entrance", "17", datetime(2026, 12, 1, 3, 0, tzinfo=UTC), ClockDirection.IN),
        ClockPunch("exit", "17", datetime(2026, 12, 1, 13, 5, 30, tzinfo=UTC), ClockDirection.OUT),
        ClockPunch("entrance", "0042", _START, ClockDirection.UNKNOWN),
    )


_FAKE_HEADER = b"terminal,clock_user_id,punched_at,direction\n"


@pytest.mark.parametrize(
    ("content", "line", "problem"),
    [
        (b"", 1, PunchFileProblem.COLUMNS),
        (b"name,clock_user_id,punched_at,direction\n", 1, PunchFileProblem.COLUMNS),
        (_FAKE_HEADER + b"entrance,17,2026-12-01 09:00,in\n", 2, PunchFileProblem.TIME),
        (_FAKE_HEADER + b"entrance,17,yesterday,in\n", 2, PunchFileProblem.TIME),
        (_FAKE_HEADER + b"entrance,17,2026-12-01T09:00Z,sideways\n", 2, PunchFileProblem.VALUE),
        (_FAKE_HEADER + b"entrance,17\n", 2, PunchFileProblem.COLUMNS),
        (
            _FAKE_HEADER + b"entrance," + b"9" * 25 + b",2026-12-01T09:00Z,in\n",
            2,
            PunchFileProblem.VALUE,
        ),
        (b"\xff\xfe\x00broken", None, PunchFileProblem.FORMAT),
    ],
)
async def test_fake_unreadable_file_names_the_line(
    content: bytes, line: int | None, problem: PunchFileProblem
) -> None:
    with pytest.raises(PunchFileError) as error:
        await FakeTimeClockAdapter().read_punch_file(_HOTEL, content, zone=_ZONE)
    assert (error.value.line, error.value.problem) == (line, problem)
    assert "9999" not in str(error.value)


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


def test_build_time_clock_gives_punch_file() -> None:
    assert build_time_clock(Settings(time_clock_backend="punch_file")).backend == "punch_file"
