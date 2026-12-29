"""Разбор отчёта Opera «выручка по источникам» для «Продаж» (spec 0100 §2).

Общее с остальными файлами адаптера — из `parse.py`: UTF-8, заголовок первой строкой, один
разделитель, колонки в любом порядке, любое нарушение — **отказ файлу целиком**
(`ReportRejectedError`, причина — класс и номер строки, без содержимого).

Колонки — ровно `month`, `segment`, `source`, `company`, `room_nights`, `revenue`: лишняя (имя
гостя, номер брони) отвергает файл, как у снимка «кто в доме» (ADR-004). `month` — первое число
месяца, в файле — от одного до 24 месяцев. `company` — компания или агентство брони, пусто —
частные лица: их имён в файле нет, все они — одна строка на сегмент и источник. `revenue` —
сумма в валюте отеля с точкой или запятой, без пробелов; отрицательная — сторно.
"""

from __future__ import annotations

import csv
import re
from datetime import date
from decimal import Decimal
from typing import Final

from hospitality.integrations.pms.opera_report.parse import (
    ReportRejectedError,
    _date,
    _delimiter,
    _lines,
)
from hospitality.shared.ports.pms_sales import (
    MAX_COMPANY_LENGTH,
    MAX_PRODUCTION_CODE_LENGTH,
    PmsProductionRow,
)

PRODUCTION_COLUMNS: Final = ("month", "segment", "source", "company", "room_nights", "revenue")
MAX_PRODUCTION_MONTHS: Final = 24
_NIGHTS: Final = re.compile(r"[0-9]{1,6}")
_AMOUNT: Final = re.compile(r"-?[0-9]{1,12}(?:[.,][0-9]{1,2})?")
type _Key = tuple[date, str, str, str]


def parse_production(body: bytes) -> tuple[PmsProductionRow, ...]:
    """Строки выручки по (месяц, сегмент, источник, компания); не по контракту — отказ."""
    lines = _lines(body)
    reader = csv.reader(lines, delimiter=_delimiter(lines[0]), strict=True)
    rows: dict[_Key, PmsProductionRow] = {}
    try:
        columns = _columns(next(reader))
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue  # пустая строка в конце файла — не данные
            line = reader.line_num
            row = _row(cells, columns, line)
            key = (row.month, row.segment, row.source, row.company or "")
            if key in rows:
                raise ReportRejectedError("duplicate_production_row", line)
            rows[key] = row
    except csv.Error:
        raise ReportRejectedError("row_shape", reader.line_num) from None
    # Пустой файл — сбой отчёта, а не «отель ничего не продал»: прежний остаётся в силе.
    if not 1 <= len({row.month for row in rows.values()}) <= MAX_PRODUCTION_MONTHS:
        raise ReportRejectedError("production_rows_count")
    return tuple(rows[key] for key in sorted(rows))


def _columns(header: list[str]) -> dict[str, int]:
    names = [name.strip().lower() for name in header]
    if len(set(names)) != len(names):
        raise ReportRejectedError("header", 1)
    if sorted(names) != sorted(PRODUCTION_COLUMNS):
        raise ReportRejectedError("production_columns", 1)
    return {name: index for index, name in enumerate(names)}


def _row(cells: list[str], columns: dict[str, int], line: int) -> PmsProductionRow:
    if len(cells) != len(columns):
        raise ReportRejectedError("row_shape", line)
    values = {name: cells[index].strip() for name, index in columns.items()}
    if any(not values[name] for name in PRODUCTION_COLUMNS if name != "company"):
        raise ReportRejectedError("empty_cell", line)
    # Свободный текст: символа NUL база не хранит (JSONB) — битый файл, а не 500.
    if any("\x00" in value for value in values.values()):
        raise ReportRejectedError("encoding", line)
    month = _date(values["month"], line)
    if month.day != 1:
        raise ReportRejectedError("production_month", line)
    if any(len(values[name]) > MAX_PRODUCTION_CODE_LENGTH for name in ("segment", "source")):
        raise ReportRejectedError("production_code", line)
    if len(values["company"]) > MAX_COMPANY_LENGTH:
        raise ReportRejectedError("company", line)
    if not _NIGHTS.fullmatch(values["room_nights"]):
        raise ReportRejectedError("room_nights", line)
    if not _AMOUNT.fullmatch(values["revenue"]):
        raise ReportRejectedError("revenue", line)
    return PmsProductionRow(
        month=month,
        segment=values["segment"],
        source=values["source"],
        company=values["company"] or None,
        room_nights=int(values["room_nights"]),
        revenue=Decimal(values["revenue"].replace(",", ".")),
    )
