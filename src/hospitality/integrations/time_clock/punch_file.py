"""Адаптер «файл программы подрядчика» (spec 0096 §3, ADR-028 §3): первый живой источник.

Журнала у адаптера нет: отметки приходят файлом выгрузки, который ведущий табель загружает
в кабинете, — `fetch_punches` всегда отдаёт пустую пачку и курсор возвращает как есть.
Адаптер нужен при любом исходе пробы терминала: он запасной источник живых отметок
и инструмент поотметочной сверки в пробный месяц.

Файл — CSV или XLSX — читается в песочнице (`platform/file_sandbox.read_table_isolated`,
FOUNDATION §11): разбор XLSX не идёт в процессе кабинета. Строки в отметки раскладывает
`punch_table.py`; файл не хранится.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import tzinfo
from typing import Final

from hospitality.integrations.time_clock.punch_table import punches_from_table
from hospitality.platform.file_sandbox import read_table_isolated
from hospitality.platform.file_table import TableError, TableProblem, TableRow
from hospitality.shared.ports.time_clock import (
    PUNCH_FILE_BACKEND,
    ClockBatch,
    ClockPunch,
    PunchFileError,
    PunchFileProblem,
    PunchWindow,
    TerminalState,
)

TableReader = Callable[[bytes], Awaitable[tuple[TableRow, ...]]]

_PROBLEMS: Final = {
    TableProblem.FORMAT: PunchFileProblem.FORMAT,
    TableProblem.SIZE: PunchFileProblem.SIZE,
}


class PunchFileTimeClockAdapter:
    backend = PUNCH_FILE_BACKEND

    def __init__(self, *, read_table: TableReader = read_table_isolated) -> None:
        self._read_table = read_table

    async def fetch_punches(self, tenant_id: uuid.UUID, *, cursor: str | None) -> ClockBatch:
        return ClockBatch(punches=(), cursor=cursor)

    async def read_punch_file(
        self, tenant_id: uuid.UUID, data: bytes, *, zone: tzinfo, window: PunchWindow | None = None
    ) -> tuple[ClockPunch, ...]:
        try:
            rows = await self._read_table(data)
        except TableError as error:
            raise PunchFileError(_PROBLEMS[error.problem], line=error.line) from None
        return punches_from_table(rows, zone, window)

    async def terminal_states(self, tenant_id: uuid.UUID) -> tuple[TerminalState, ...]:
        return ()

    async def check(self) -> bool:
        return True
