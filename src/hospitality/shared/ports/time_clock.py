"""Порт источника отметок табеля: приход и уход по терминалам у входа (spec 0096 §3, ADR-028).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` здесь, адаптеры —
`integrations/time_clock/` (Fake обязателен, ADR-007), общий контрактный набор тестов
(`tests/test_time_clock_port.py`), адаптер в порт кладёт только composition root
(`set_time_clock`), выбор — `TIME_CLOCK_BACKEND`.

Порт отдаёт отметки — терминал, номер работника в терминале, время в UTC, направление — и
ничего сверх: полей для имени, способа проверки и фото в контракте нет (биометрию не берём,
ADR-028). Откуда отметки — журнал терминала, файл программы подрядчика или память Fake, —
знает адаптер; кто такой номер в терминале — модуль `timesheet`.

Отметка и пачка проверяют себя при создании: адаптер не может отдать ядру отметку, которая
не ляжет в колонки `timesheet_punches` (длины — те же, что у колонок), или наивное время.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Final, Protocol

# Длины — колонки `timesheet_punches` и `timesheet_sync_state` (spec 0096 §4).
MAX_TERMINAL_KEY_LENGTH: Final = 32
MAX_CLOCK_USER_ID_LENGTH: Final = 24
MAX_CURSOR_LENGTH: Final = 255
# Адаптер «файл программы подрядчика»: у отеля с ним отметки загружает ведущий табель.
PUNCH_FILE_BACKEND: Final = "punch_file"
# Окно правдоподобной отметки файла: выгрузка — это месяц-два, а не годы (sec#54).
PUNCH_FILE_MAX_AGE: Final = timedelta(days=400)
PUNCH_FILE_MAX_AHEAD: Final = timedelta(days=1)


class ClockDirection(enum.StrEnum):
    """Направление отметки: по роли терминала или по состоянию из записи (spec 0096 §3)."""

    IN = "in"
    OUT = "out"
    UNKNOWN = "unknown"


class TerminalFailure(enum.StrEnum):
    """Класс причины, по которой терминал не отдаёт отметки (spec 0096 §8, ERR-CLOCK-*)."""

    UNREACHABLE = "unreachable"
    AUTH_REJECTED = "auth_rejected"
    LOG_UNREADABLE = "log_unreadable"
    LOG_CLEARED = "log_cleared"


def _require_short_text(value: str, *, name: str, limit: int) -> None:
    if not value or value != value.strip() or len(value) > limit or not value.isprintable():
        raise ValueError(f"{name} must be 1..{limit} printable characters without edge spaces")


def _require_utc(value: datetime, *, name: str) -> None:
    if value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be an aware UTC datetime")


@dataclass(frozen=True)
class ClockPunch:
    """Одна отметка: где, чей номер в терминале, когда (UTC) и в какую сторону."""

    terminal_key: str
    clock_user_id: str
    punched_at: datetime
    direction: ClockDirection = ClockDirection.UNKNOWN

    def __post_init__(self) -> None:
        _require_short_text(self.terminal_key, name="terminal_key", limit=MAX_TERMINAL_KEY_LENGTH)
        _require_short_text(
            self.clock_user_id, name="clock_user_id", limit=MAX_CLOCK_USER_ID_LENGTH
        )
        _require_utc(self.punched_at, name="punched_at")
        if not isinstance(self.direction, ClockDirection):
            raise ValueError("direction must be a ClockDirection")


@dataclass(frozen=True)
class PunchWindow:
    """Время, в котором отметка файла правдоподобна: `earliest <= время <= latest`.

    Вне окна — `PunchFileError(TIME)` с номером строки: опечатка в годе не должна попасть
    в табель и растянуть пересчёт дней на годы.
    """

    earliest: datetime
    latest: datetime

    @classmethod
    def around(cls, now: datetime) -> PunchWindow:
        return cls(now - PUNCH_FILE_MAX_AGE, now + PUNCH_FILE_MAX_AHEAD)

    def __contains__(self, moment: object) -> bool:
        return isinstance(moment, datetime) and self.earliest <= moment <= self.latest


@dataclass(frozen=True)
class ClockBatch:
    """Отметки после курсора и курсор, с которого спросить в следующий раз.

    Курсор — непрозрачная строка адаптера: ядро его хранит и возвращает, но не читает.
    """

    punches: tuple[ClockPunch, ...]
    cursor: str | None

    def __post_init__(self) -> None:
        if self.cursor is not None and not 0 < len(self.cursor) <= MAX_CURSOR_LENGTH:
            raise ValueError(f"cursor must be 1..{MAX_CURSOR_LENGTH} characters")


@dataclass(frozen=True)
class TerminalState:
    """Терминал отеля глазами адаптера: для плашек кабинета и алертов (spec 0096 §8).

    `clock_drift_seconds` — часы терминала минус часы сервера; `None` — адаптер их не знает.
    """

    key: str
    name: str
    responding: bool
    last_punch_at: datetime | None = None
    clock_drift_seconds: int | None = None
    failure: TerminalFailure | None = None

    def __post_init__(self) -> None:
        _require_short_text(self.key, name="key", limit=MAX_TERMINAL_KEY_LENGTH)
        if not self.name.strip():
            raise ValueError("name must not be blank")
        if self.last_punch_at is not None:
            _require_utc(self.last_punch_at, name="last_punch_at")


class PunchFileProblem(enum.StrEnum):
    """Класс причины, по которой файл отметок не разобран."""

    FORMAT = "format"  # не CSV и не XLSX, кодировка, битый архив
    SIZE = "size"  # больше потолка: байтов, строк, времени разбора или периода отметок
    COLUMNS = "columns"  # нет колонок номера и времени или строка не той ширины
    TIME = "time"  # время не разобрано или вне окна `PunchWindow`
    VALUE = "value"  # номер, терминал или направление не подходят


class PunchColumn(enum.StrEnum):
    """Колонка, без которой отметку не собрать: её называет отказ `columns` (#1479)."""

    NUMBER = "number"  # номер работника в терминале
    TIME = "time"  # время отметки — одной колонкой или датой и временем порознь


class PunchFileError(ValueError):
    """Файл отметок не разобран. `line` — номер строки файла (с 1), `None` — файл целиком.

    `missing` — при `columns`: каких колонок не нашлось (пусто — адаптер не называет).
    Текст — класс причины, номер строки и названия ролей колонок, без содержимого: в строке
    номер работника и, у выгрузки подрядчика, его имя, а сообщение уходит в лог.
    """

    def __init__(
        self,
        problem: PunchFileProblem,
        *,
        line: int | None = None,
        missing: tuple[PunchColumn, ...] = (),
    ) -> None:
        text = problem.value if line is None else f"line {line}: {problem.value}"
        if missing:
            text += " (" + ", ".join(column.value for column in missing) + ")"
        super().__init__(text)
        self.problem = problem
        self.line = line
        self.missing = missing


class UnknownCursorError(ValueError):
    """Адаптер не выдавал этот курсор: журнал терминала очищен или адаптер сменили.

    Ядро читает журнал с начала (`ON CONFLICT DO NOTHING` не задвоит отметки) и говорит о
    сбросе ведущему табель и команде — ERR-CLOCK-005 (#1481).
    """


class TimeClockNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


class TimeClockPort(Protocol):
    """Источник отметок табеля.

    Контракт (общие тесты — `tests/test_time_clock_port.py`):
    - `fetch_punches` — отметки после `cursor` (`None` — с начала) и новый курсор; повтор
      с тем же курсором отдаёт те же отметки (P-8) — и новые, если они успели прийти;
      нового нет — пустая пачка; курсор, которого адаптер не выдавал, — `UnknownCursorError`.
      Адаптер без журнала (`punch_file`) отдаёт пустую пачку и курсор возвращает как есть;
    - `read_punch_file` — разбор файла отметок в те же `ClockPunch`; файл не хранится;
      время без пояса — местное время отеля в `zone`; не разобран — `PunchFileError`;
      отметка вне `window` (если задано) — `PunchFileError(TIME)` с номером её строки;
    - `terminal_states` — все терминалы отеля и их состояние; терминала нет в ответе — его
      убрали из настроек, ядро забывает его состояние;
    - отметки и терминалы отелей независимы: данные одного отеля не видны другому;
    - `check` — health адаптера (§8 правило 1): `True`, если источник готов.
    """

    backend: str

    async def fetch_punches(self, tenant_id: uuid.UUID, *, cursor: str | None) -> ClockBatch: ...

    async def read_punch_file(
        self, tenant_id: uuid.UUID, data: bytes, *, zone: tzinfo, window: PunchWindow | None = None
    ) -> tuple[ClockPunch, ...]: ...

    async def terminal_states(self, tenant_id: uuid.UUID) -> tuple[TerminalState, ...]: ...

    async def check(self) -> bool: ...


_time_clock: TimeClockPort | None = None


def set_time_clock(time_clock: TimeClockPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _time_clock
    _time_clock = time_clock


def get_time_clock() -> TimeClockPort:
    """Адаптер процесса; не положен — `TimeClockNotConfiguredError`."""
    if _time_clock is None:
        raise TimeClockNotConfiguredError(
            "time clock is not configured: composition root must call set_time_clock()"
        )
    return _time_clock


def time_clock_or_none() -> TimeClockPort | None:
    """То же без исключения — для тестов, возвращающих прежний адаптер на место."""
    return _time_clock
