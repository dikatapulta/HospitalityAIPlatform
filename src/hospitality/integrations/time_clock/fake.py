"""Fake-адаптер источника отметок (ADR-007, spec 0096 §3): «терминалы» в памяти процесса.

Обычный адаптер порта `TimeClockPort`: тот же контракт и те же контрактные тесты, что у
живых адаптеров (`punch_file`, `zk_pull` — задачи #1479, #1480). У отеля — журнал отметок,
который тесты и dev пополняют `publish`, и терминалы, которые заводит `add_terminal`.
Курсор — число уже отданных отметок журнала строкой.

Файл отметок Fake — простой CSV (UTF-8, первая строка — заголовок):
`terminal,clock_user_id,punched_at,direction`; время — ISO 8601 с поясом (пояс отеля `zone`
Fake не нужен), направление — `in` | `out` | `unknown` или пусто. Им же dev и демо грузят
выдуманные отметки.

Для тестов, dev и демо; на staging и копии живых отметок нет — память у каждого процесса своя.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, tzinfo
from typing import Final

from hospitality.shared.ports.time_clock import (
    ClockBatch,
    ClockDirection,
    ClockPunch,
    PunchFileError,
    PunchFileProblem,
    PunchWindow,
    TerminalFailure,
    TerminalState,
    UnknownCursorError,
)

DEFAULT_BATCH_SIZE: Final = 500
FILE_HEADER: Final = ("terminal", "clock_user_id", "punched_at", "direction")


class FakeTimeClockAdapter:
    backend = "fake"

    def __init__(self, *, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self._batch_size = batch_size
        self._journal: dict[uuid.UUID, list[ClockPunch]] = {}
        self._terminals: dict[uuid.UUID, dict[str, TerminalState]] = {}

    async def fetch_punches(self, tenant_id: uuid.UUID, *, cursor: str | None) -> ClockBatch:
        journal = self._journal.get(tenant_id, [])
        start = _offset(cursor, len(journal))
        end = min(start + self._batch_size, len(journal))
        return ClockBatch(punches=tuple(journal[start:end]), cursor=str(end))

    async def read_punch_file(
        self, tenant_id: uuid.UUID, data: bytes, *, zone: tzinfo, window: PunchWindow | None = None
    ) -> tuple[ClockPunch, ...]:
        return parse_punch_csv(data, window)

    async def terminal_states(self, tenant_id: uuid.UUID) -> tuple[TerminalState, ...]:
        return tuple(self._terminals.get(tenant_id, {}).values())

    async def check(self) -> bool:
        return True

    # --- Терминалы отеля: правки тестов и dev -----------------------------

    def publish(self, tenant_id: uuid.UUID, punches: Iterable[ClockPunch]) -> None:
        """Терминалы записали отметки: они уйдут следующим `fetch_punches` после курсора."""
        journal = self._journal.setdefault(tenant_id, [])
        for punch in punches:
            journal.append(punch)
            terminals = self._terminals.get(tenant_id, {})
            known = terminals.get(punch.terminal_key)
            if known is not None and (
                known.last_punch_at is None or punch.punched_at > known.last_punch_at
            ):
                terminals[known.key] = dataclasses.replace(known, last_punch_at=punch.punched_at)

    def add_terminal(self, tenant_id: uuid.UUID, key: str, name: str) -> TerminalState:
        """Завести отвечающий терминал; ключ уже есть — `ValueError` (опечатка теста)."""
        terminals = self._terminals.setdefault(tenant_id, {})
        if key in terminals:
            raise ValueError(f"terminal {key!r} already exists")
        terminals[key] = TerminalState(key=key, name=name, responding=True)
        return terminals[key]

    def set_clock_drift(self, tenant_id: uuid.UUID, key: str, seconds: int | None) -> TerminalState:
        """Часы терминала разошлись с сервером на `seconds` (плюс — терминал спешит)."""
        terminals = self._terminals[tenant_id]
        terminals[key] = dataclasses.replace(terminals[key], clock_drift_seconds=seconds)
        return terminals[key]

    def remove_terminal(self, tenant_id: uuid.UUID, key: str) -> None:
        """Терминал убрали из настроек отеля: в `terminal_states` его больше нет."""
        del self._terminals[tenant_id][key]

    def clear_journal(self, tenant_id: uuid.UUID) -> None:
        """Журнал терминалов очищен: прежние курсоры больше не признаются."""
        self._journal[tenant_id] = []

    def fail_terminal(
        self, tenant_id: uuid.UUID, key: str, failure: TerminalFailure | None
    ) -> TerminalState:
        """Терминал перестал отвечать по причине `failure`; `None` — снова отвечает."""
        terminals = self._terminals[tenant_id]
        terminals[key] = dataclasses.replace(
            terminals[key], responding=failure is None, failure=failure
        )
        return terminals[key]


def _offset(cursor: str | None, journal_length: int) -> int:
    """Курсор Fake — число отданных отметок; чужой или из будущего — `UnknownCursorError`."""
    if cursor is None:
        return 0
    if not cursor.isdigit() or int(cursor) > journal_length:
        raise UnknownCursorError("cursor was not issued by this adapter")
    return int(cursor)


def parse_punch_csv(data: bytes, window: PunchWindow | None = None) -> tuple[ClockPunch, ...]:
    """Разбор CSV Fake; ошибка — `PunchFileError` с номером строки, без её содержимого."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise PunchFileError(PunchFileProblem.FORMAT) from None
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or tuple(cell.strip() for cell in rows[0]) != FILE_HEADER:
        raise PunchFileError(PunchFileProblem.COLUMNS, line=1)
    punches: list[ClockPunch] = []
    for number, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        punch = _parse_row(row, number)
        if window is not None and punch.punched_at not in window:
            raise PunchFileError(PunchFileProblem.TIME, line=number)
        punches.append(punch)
    return tuple(punches)


def _parse_row(row: list[str], line: int) -> ClockPunch:
    if len(row) != len(FILE_HEADER):
        raise PunchFileError(PunchFileProblem.COLUMNS, line=line)
    terminal, clock_user_id, punched_at, direction = (cell.strip() for cell in row)
    try:
        moment = datetime.fromisoformat(punched_at)
    except ValueError:
        raise PunchFileError(PunchFileProblem.TIME, line=line) from None
    if moment.tzinfo is None:
        raise PunchFileError(PunchFileProblem.TIME, line=line)
    if direction not in {"", *ClockDirection}:
        raise PunchFileError(PunchFileProblem.VALUE, line=line)
    try:
        return ClockPunch(
            terminal_key=terminal,
            clock_user_id=clock_user_id,
            punched_at=moment.astimezone(UTC),
            direction=ClockDirection(direction or ClockDirection.UNKNOWN),
        )
    except ValueError:  # длина или пустой номер
        raise PunchFileError(PunchFileProblem.VALUE, line=line) from None
