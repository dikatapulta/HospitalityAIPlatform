"""Разбор отчётов Opera для «Продаж»: наличие по категориям и блоки групп (spec 0100 §2).

Общее с остальными файлами адаптера — из `parse.py`: UTF-8 (BOM допустим), заголовок первой
строкой, один разделитель `,` `;` или табуляция, колонки в любом порядке, даты `YYYY-MM-DD` или
`DD.MM.YYYY`, любое нарушение — **отказ файлу целиком** (`ReportRejectedError`, причина — класс
и номер строки, без содержимого).

- Наличие по категориям (`parse_availability_by_type`): колонки — ровно `date`, `room_type`,
  `free_rooms`. У каждой категории — строка на каждую ночь, ночи подряд, от 1 до 731: «нет строки»
  не значит «мест нет».
- Блоки (`parse_blocks`): строка на блок и категорию — `block_code`, `arrival`, `departure`,
  `status`, `room_type`, `rooms`, `picked_up` и необязательные `cutoff_date`, `arrived`,
  `cancelled`. Строки одного блока сходятся в датах, состоянии и сроке снятия. Лишняя колонка
  (название группы, компания, имя) отвергает файл, как у снимка «кто в доме» (ADR-004). Файл
  из одного заголовка — блоков нет, это снимок, а не отказ.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import Final

from hospitality.integrations.pms.opera_report.parse import (
    _WHOLE_NUMBER,
    MAX_FREE_ROOMS,
    MIN_FREE_ROOMS,
    ReportRejectedError,
    _date,
    _delimiter,
    _lines,
)
from hospitality.shared.ports.pms_sales import (
    MAX_BLOCK_CODE_LENGTH,
    MAX_BLOCK_STATUS_LENGTH,
    MAX_ROOM_TYPE_LENGTH,
    PmsBlock,
    PmsBlockRoomType,
    PmsRoomTypeNight,
)

TYPE_AVAILABILITY_COLUMNS: Final = ("date", "room_type", "free_rooms")
# Горизонт — сколько отдаёт отчёт; просим год (spec 0100 §2), предел — два.
MAX_TYPE_AVAILABILITY_NIGHTS: Final = 731
BLOCK_REQUIRED_COLUMNS: Final = (
    "block_code",
    "arrival",
    "departure",
    "status",
    "room_type",
    "rooms",
    "picked_up",
)
BLOCK_OPTIONAL_COLUMNS: Final = ("cutoff_date", "arrived", "cancelled")
MAX_BLOCK_COUNT: Final = 9999
_COUNT: Final = re.compile(r"[0-9]{1,4}")


def parse_availability_by_type(body: bytes) -> tuple[PmsRoomTypeNight, ...]:
    """Строки наличия по категориям, по возрастанию (ночь, категория); не по контракту — отказ."""
    lines = _lines(body)
    reader = csv.reader(lines, delimiter=_delimiter(lines[0]), strict=True)
    free_by_key: dict[tuple[date, str], int] = {}  # (ночь, категория) → свободно
    try:
        columns = _type_columns(next(reader))
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue  # пустая строка в конце файла — не ночь
            line = reader.line_num
            values = _values(cells, columns, line)
            if not all(values.values()):
                raise ReportRejectedError("empty_cell", line)
            key = (_date(values["date"], line), _room_type(values, line))
            if key in free_by_key:
                raise ReportRejectedError("duplicate_type_night", line)
            free_by_key[key] = _free_rooms(values["free_rooms"], line)
    except csv.Error:
        raise ReportRejectedError("row_shape", reader.line_num) from None
    nights = sorted({night for night, _ in free_by_key})
    if not 1 <= len(nights) <= MAX_TYPE_AVAILABILITY_NIGHTS:
        raise ReportRejectedError("type_nights_count")
    for previous, current in pairwise(nights):
        if current - previous != timedelta(days=1):
            raise ReportRejectedError("type_gap")
    room_types = {room_type for _, room_type in free_by_key}
    if len(free_by_key) != len(nights) * len(room_types):
        raise ReportRejectedError("type_gap")  # у какой-то ночи нет какой-то категории
    return tuple(
        PmsRoomTypeNight(night=night, room_type=room_type, free_rooms=free)
        for (night, room_type), free in sorted(free_by_key.items())
    )


@dataclass
class _BlockDraft:
    """Блок, собираемый по строкам: поля шапки с первой строки, категории — по одной."""

    arrival: date
    departure: date
    status: str
    cutoff: date | None
    room_types: dict[str, PmsBlockRoomType]


def parse_blocks(body: bytes) -> tuple[PmsBlock, ...]:
    """Блоки из файла, по коду блока; категории — по коду категории; не по контракту — отказ."""
    lines = _lines(body)
    reader = csv.reader(lines, delimiter=_delimiter(lines[0]), strict=True)
    drafts: dict[str, _BlockDraft] = {}
    try:
        columns = _block_columns(next(reader))
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue  # пустая строка в конце файла — не блок
            _add_block_row(drafts, _values(cells, columns, reader.line_num), reader.line_num)
    except csv.Error:
        raise ReportRejectedError("row_shape", reader.line_num) from None
    return tuple(
        PmsBlock(
            block_code=code,
            arrival=draft.arrival,
            departure=draft.departure,
            status=draft.status,
            cutoff=draft.cutoff,
            room_types=tuple(draft.room_types[name] for name in sorted(draft.room_types)),
        )
        for code, draft in sorted(drafts.items())
    )


def _add_block_row(drafts: dict[str, _BlockDraft], values: dict[str, str], line: int) -> None:
    if any(not values[name] for name in BLOCK_REQUIRED_COLUMNS):
        raise ReportRejectedError("empty_cell", line)
    code, status = values["block_code"], values["status"]
    if len(code) > MAX_BLOCK_CODE_LENGTH:
        raise ReportRejectedError("block_code", line)
    if len(status) > MAX_BLOCK_STATUS_LENGTH:
        raise ReportRejectedError("block_status", line)
    arrival, departure = _date(values["arrival"], line), _date(values["departure"], line)
    if departure < arrival:
        raise ReportRejectedError("dates_order", line)
    cutoff_cell = values.get("cutoff_date", "")
    cutoff = _date(cutoff_cell, line) if cutoff_cell else None
    room_type = _room_type(values, line)
    item = PmsBlockRoomType(
        room_type=room_type,
        rooms=_count(values["rooms"], line),
        picked_up=_count(values["picked_up"], line),
        arrived=_optional_count(values, "arrived", line),
        cancelled=_optional_count(values, "cancelled", line),
    )
    draft = drafts.setdefault(code, _BlockDraft(arrival, departure, status, cutoff, {}))
    if (draft.arrival, draft.departure, draft.status, draft.cutoff) != (
        arrival,
        departure,
        status,
        cutoff,
    ):
        raise ReportRejectedError("block_mismatch", line)
    if room_type in draft.room_types:
        raise ReportRejectedError("duplicate_block_type", line)
    draft.room_types[room_type] = item


def _type_columns(header: list[str]) -> dict[str, int]:
    names = [name.strip().lower() for name in header]
    if len(set(names)) != len(names):
        raise ReportRejectedError("header", 1)
    if sorted(names) != sorted(TYPE_AVAILABILITY_COLUMNS):
        raise ReportRejectedError("type_columns", 1)
    return {name: index for index, name in enumerate(names)}


def _block_columns(header: list[str]) -> dict[str, int]:
    names = [name.strip().lower() for name in header]
    if len(set(names)) != len(names):
        raise ReportRejectedError("header", 1)
    if any(name not in (*BLOCK_REQUIRED_COLUMNS, *BLOCK_OPTIONAL_COLUMNS) for name in names):
        raise ReportRejectedError("block_extra_column", 1)
    if any(name not in names for name in BLOCK_REQUIRED_COLUMNS):
        raise ReportRejectedError("block_missing_column", 1)
    return {name: index for index, name in enumerate(names)}


def _values(cells: list[str], columns: dict[str, int], line: int) -> dict[str, str]:
    if len(cells) != len(columns):
        raise ReportRejectedError("row_shape", line)
    return {name: cells[index].strip() for name, index in columns.items()}


def _room_type(values: dict[str, str], line: int) -> str:
    room_type = values["room_type"]
    if len(room_type) > MAX_ROOM_TYPE_LENGTH:
        raise ReportRejectedError("room_type", line)
    return room_type


def _free_rooms(value: str, line: int) -> int:
    # `[0-9]`, а не `isdigit()`: арабские и прочие цифры Unicode — не число Opera.
    if not _WHOLE_NUMBER.fullmatch(value) or not MIN_FREE_ROOMS <= int(value) <= MAX_FREE_ROOMS:
        raise ReportRejectedError("free_rooms", line)
    return int(value)


def _count(value: str, line: int) -> int:
    if not _COUNT.fullmatch(value):
        raise ReportRejectedError("block_count", line)
    return int(value)


def _optional_count(values: dict[str, str], name: str, line: int) -> int | None:
    if name not in values:
        return None  # колонки нет: отчёт Opera этого числа не отдаёт
    if not values[name]:
        raise ReportRejectedError("empty_cell", line)
    return _count(values[name], line)
