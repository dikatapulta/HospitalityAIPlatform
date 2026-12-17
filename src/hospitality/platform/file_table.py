"""Таблица из загруженного файла: строки ячеек CSV или XLSX (spec 0096 §3, FOUNDATION §11).

Чистые функции без БД и без хранилища; исполняются только в дочернем процессе песочницы
(`file_sandbox.read_table_isolated`) — разбор XLSX не идёт в процессе, который обслуживает
кабинет. Что значат колонки, решает потребитель: здесь только ячейки текстом.

- CSV: UTF-8 (с BOM или без), UTF-16 с BOM, иначе Windows-1251 — так сохраняет русский Excel.
  Разделитель — `;`, `,` или табуляция: какого больше в первых 20 строках.
- XLSX — первый лист книги: `zipfile` и потоковый expat; часть с DTD отвергается до разбора
  (ни «миллиарда смешков», ни внешних сущностей), часть больше `_PART_MAX_BYTES` после
  распаковки — zip-бомба. Число в ячейке с форматом даты — «2026-12-01T09:00:00» (без пояса,
  как в ячейке), только время — «09:00:00», только дата — «2026-12-01»; длительность («[h]:mm») —
  «176:30». Прочее число — как в ячейке, без хвостовых нулей. Формулы не считаются: берётся
  значение, которое сохранил Excel.

Строка таблицы помнит номер строки файла — по нему потребитель называет строку в отказе.
Пустые строки и пустые ячейки в конце строки не возвращаются; ячейка длиннее `MAX_CELL_CHARS`
обрезается, столбцы правее `MAX_TABLE_COLUMNS` не читаются; строк, ячеек или знаков больше
потолков — отказ `size` с номером строки.
"""

from __future__ import annotations

import csv
import enum
import io
import posixpath
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from xml.parsers import expat

MAX_TABLE_ROWS: Final = 100_000
# Форма ручного табеля отеля шире 32: четыре графы, 31 день и итоги правее (#1597).
MAX_TABLE_COLUMNS: Final = 64
MAX_CELL_CHARS: Final = 100
# Ячеек и знаков во всей таблице. Потолки держат память родителя, который получает таблицу
# из песочницы: ячейка в нём — отдельный объект Python (~80 байт), и 100 000 строк по 32
# ячейки занимали ~250 МБ процесса кабинета (sec#53). Под этими потолками худшая таблица —
# ~75 МБ на пике при любой ширине строки. Месяц отметок отеля в 400 работников — около
# 30 000 строк по 10–13 ячеек.
MAX_TABLE_CELLS: Final = 500_000
MAX_TABLE_CHARS: Final = 8 * 1024 * 1024
# Часть XLSX после распаковки: лист в 100 000 строк — десятки мегабайт, больше — бомба.
_PART_MAX_BYTES: Final = 64 * 1024 * 1024
_CHUNK: Final = 1024 * 1024
_DELIMITERS: Final = (";", ",", "\t")
_DELIMITER_SAMPLE_LINES: Final = 20

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main "
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships "
_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships "
# Встроенные форматы Excel (ECMA-376, ч. 1, §18.8.30): 14–17 — дата, 18–21, 45, 47 — время,
# 46 — длительность, 22 и местные 27–36, 50–58 — дата со временем.
_BUILTIN_DATE: Final = frozenset({14, 15, 16, 17})
_BUILTIN_TIME: Final = frozenset({18, 19, 20, 21, 45, 47})
_BUILTIN_ELAPSED: Final = frozenset({46})
_BUILTIN_DATETIME: Final = frozenset({22, *range(27, 37), *range(50, 59)})
_FORMAT_NOISE = re.compile(r'"[^"]*"|\\.|_.|\*.')
_FORMAT_BRACKETS = re.compile(r"\[[^\]]*\]")
_CELL_REF = re.compile(r"([A-Z]{1,3})(\d+)")


class TableProblem(enum.StrEnum):
    """Класс причины, по которой таблица не прочитана."""

    FORMAT = "format"  # не CSV и не XLSX, кодировка, битый архив, DTD
    SIZE = "size"  # строк больше MAX_TABLE_ROWS, часть-бомба, разбор не уложился в лимит


class TableError(ValueError):
    """Таблица не прочитана. `line` — строка файла (с 1), `None` — файл целиком."""

    def __init__(self, problem: TableProblem, *, line: int | None = None) -> None:
        super().__init__(problem.value if line is None else f"line {line}: {problem.value}")
        self.problem = problem
        self.line = line


@dataclass(frozen=True, slots=True)
class TableRow:
    line: int
    cells: tuple[str, ...]


def read_table(data: bytes) -> tuple[TableRow, ...]:
    """Строки таблицы CSV или XLSX; не читается — `TableError`."""
    if data.startswith(b"PK\x03\x04"):
        return _xlsx_rows(data)
    if data.startswith(b"\xd0\xcf\x11\xe0"):  # старый .xls — сохранить как XLSX или CSV
        raise TableError(TableProblem.FORMAT)
    return _csv_rows(data)


class _Rows:
    """Непустые строки таблицы с потолками числа строк, ячеек и знаков.

    Пустые ячейки в конце строки отбрасываются: они не несут данных, а в потолок ячеек шли бы.
    """

    def __init__(self) -> None:
        self.rows: list[TableRow] = []
        self._cells = 0
        self._chars = 0

    def add(self, line: int, cells: list[str]) -> None:
        cut = [cell.strip()[:MAX_CELL_CHARS] for cell in cells[:MAX_TABLE_COLUMNS]]
        while cut and not cut[-1]:
            cut.pop()
        if not cut:
            return
        self._cells += len(cut)
        self._chars += sum(len(cell) for cell in cut)
        if (
            len(self.rows) >= MAX_TABLE_ROWS
            or self._cells > MAX_TABLE_CELLS
            or self._chars > MAX_TABLE_CHARS
        ):
            raise TableError(TableProblem.SIZE, line=line)
        self.rows.append(TableRow(line, tuple(cut)))


# --- CSV ----------------------------------------------------------------------


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings: tuple[str, ...] = ("utf-16",)
    else:
        encodings = ("utf-8-sig", "cp1251")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text
    raise TableError(TableProblem.FORMAT)


def _csv_rows(data: bytes) -> tuple[TableRow, ...]:
    text = _decode(data)
    sample = [line for line in text.splitlines()[:_DELIMITER_SAMPLE_LINES] if line.strip()]
    counts = {mark: sum(line.count(mark) for line in sample) for mark in _DELIMITERS}
    delimiter = max(_DELIMITERS, key=counts.__getitem__) if any(counts.values()) else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows = _Rows()
    line = 1
    try:
        for cells in reader:
            rows.add(line, cells)
            line = reader.line_num + 1
    except csv.Error:
        raise TableError(TableProblem.FORMAT, line=reader.line_num or 1) from None
    return tuple(rows.rows)


# --- XLSX ---------------------------------------------------------------------


class _ForbiddenDtdError(Exception):
    """В части XLSX есть DTD — такой файл не разбирается."""


class _PartTooLargeError(Exception):
    """Часть XLSX больше потолка после распаковки."""


def _parse(
    archive: zipfile.ZipFile,
    name: str,
    start: Callable[[str, dict[str, str]], None],
    end: Callable[[str], None] | None = None,
    chars: Callable[[str], None] | None = None,
) -> None:
    """Потоковый разбор части архива: кусками, с потолком размера и без DTD."""

    def forbid_dtd(*_: object) -> None:
        raise _ForbiddenDtdError

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = forbid_dtd
    parser.EntityDeclHandler = forbid_dtd
    parser.ExternalEntityRefHandler = forbid_dtd  # type: ignore[assignment]
    parser.StartElementHandler = start
    if end is not None:
        parser.EndElementHandler = end
    if chars is not None:
        parser.CharacterDataHandler = chars
    total = 0
    with archive.open(name) as stream:
        while chunk := stream.read(_CHUNK):
            total += len(chunk)
            if total > _PART_MAX_BYTES:
                raise _PartTooLargeError
            parser.Parse(chunk, False)
    parser.Parse(b"", True)


def _xlsx_rows(data: bytes) -> tuple[TableRow, ...]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            date1904, sheet = _first_sheet(archive)
            if sheet not in names:
                raise TableError(TableProblem.FORMAT)
            shared = _shared_strings(archive) if "xl/sharedStrings.xml" in names else []
            formats = _cell_formats(archive) if "xl/styles.xml" in names else []
            return _sheet_rows(archive, sheet, shared, formats, date1904)
    except TableError:
        raise
    except _PartTooLargeError:
        raise TableError(TableProblem.SIZE) from None
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        KeyError,
        IndexError,
        ValueError,
        OverflowError,
        EOFError,
        OSError,
        NotImplementedError,
        expat.ExpatError,
        _ForbiddenDtdError,
    ):
        # Любой сбой разбора книги — «файл не читается»: перечислять, чем ломается
        # кривой архив, бессмысленно; повтор того же файла упадёт так же.
        raise TableError(TableProblem.FORMAT) from None


def _first_sheet(archive: zipfile.ZipFile) -> tuple[bool, str]:
    """Признак системы дат 1904 и путь первого листа книги."""
    state: dict[str, str] = {}

    def on_workbook(name: str, attrs: dict[str, str]) -> None:
        if name == _MAIN + "workbookPr":
            state["date1904"] = attrs.get("date1904", "")
        elif name == _MAIN + "sheet" and "rid" not in state:
            state["rid"] = attrs.get(_DOC_REL + "id", "")

    _parse(archive, "xl/workbook.xml", on_workbook)

    def on_rels(name: str, attrs: dict[str, str]) -> None:
        if name == _PKG_REL + "Relationship" and attrs.get("Id") == state.get("rid"):
            state["target"] = attrs.get("Target", "")

    _parse(archive, "xl/_rels/workbook.xml.rels", on_rels)
    target = state.get("target", "")
    if not target:
        raise TableError(TableProblem.FORMAT)
    path = target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target)
    return state.get("date1904", "").lower() in {"1", "true"}, posixpath.normpath(path)


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    strings: list[str] = []
    parts: list[str] = []
    depth = {"t": 0, "rph": 0}

    def start(name: str, _attrs: dict[str, str]) -> None:
        if name == _MAIN + "si":
            parts.clear()
        elif name == _MAIN + "rPh":
            depth["rph"] += 1
        elif name == _MAIN + "t":
            depth["t"] += 1

    def end(name: str) -> None:
        if name == _MAIN + "si":
            strings.append("".join(parts)[: MAX_CELL_CHARS * 2])
        elif name == _MAIN + "rPh":
            depth["rph"] -= 1
        elif name == _MAIN + "t":
            depth["t"] -= 1

    def chars(text: str) -> None:
        if depth["t"] and not depth["rph"]:
            parts.append(text)

    _parse(archive, "xl/sharedStrings.xml", start, end, chars)
    return strings


class _Kind(enum.Enum):
    PLAIN = "plain"
    DATE = "date"
    TIME = "time"
    DATETIME = "datetime"
    ELAPSED = "elapsed"


def _cell_formats(archive: zipfile.ZipFile) -> list[_Kind]:
    """Вид числа по индексу стиля ячейки (`cellXfs`)."""
    codes: dict[int, str] = {}
    ids: list[int] = []
    inside = {"cellXfs": False}

    def start(name: str, attrs: dict[str, str]) -> None:
        if name == _MAIN + "numFmt":
            codes[int(attrs.get("numFmtId", "0"))] = attrs.get("formatCode", "")
        elif name == _MAIN + "cellXfs":
            inside["cellXfs"] = True
        elif name == _MAIN + "xf" and inside["cellXfs"]:
            ids.append(int(attrs.get("numFmtId", "0")))

    def end(name: str) -> None:
        if name == _MAIN + "cellXfs":
            inside["cellXfs"] = False

    _parse(archive, "xl/styles.xml", start, end)
    return [_format_kind(number, codes.get(number)) for number in ids]


def _format_kind(number: int, code: str | None) -> _Kind:
    if code is None:
        for builtin, kind in (
            (_BUILTIN_DATE, _Kind.DATE),
            (_BUILTIN_TIME, _Kind.TIME),
            (_BUILTIN_ELAPSED, _Kind.ELAPSED),
            (_BUILTIN_DATETIME, _Kind.DATETIME),
        ):
            if number in builtin:
                return kind
        return _Kind.PLAIN
    bare = _FORMAT_NOISE.sub("", code).split(";")[0]
    if re.search(r"\[(h+|m+|s+)\]", bare, re.IGNORECASE):
        return _Kind.ELAPSED
    bare = _FORMAT_BRACKETS.sub("", bare).lower()
    has_date = "y" in bare or "d" in bare
    has_time = "h" in bare or "s" in bare
    if has_date and has_time:
        return _Kind.DATETIME
    if has_date or ("m" in bare and not has_time):
        return _Kind.DATE
    return _Kind.TIME if has_time else _Kind.PLAIN


def _sheet_rows(
    archive: zipfile.ZipFile,
    sheet: str,
    shared: list[str],
    formats: list[_Kind],
    date1904: bool,
) -> tuple[TableRow, ...]:
    rows = _Rows()
    row: dict[int, str] = {}
    cell: dict[str, str] = {}
    text: list[str] = []
    state = {"line": 0, "column": -1, "collect": 0}

    def start(name: str, attrs: dict[str, str]) -> None:
        if name == _MAIN + "row":
            state["line"] = int(attrs.get("r") or state["line"] + 1)
            state["column"] = -1
            row.clear()
        elif name == _MAIN + "c":
            cell.clear()
            cell.update(attrs)
            text.clear()
            match = _CELL_REF.fullmatch(attrs.get("r", ""))
            state["column"] = _column_index(match.group(1)) if match else state["column"] + 1
        elif name in (_MAIN + "v", _MAIN + "t"):
            state["collect"] += 1

    def end(name: str) -> None:
        if name in (_MAIN + "v", _MAIN + "t"):
            state["collect"] -= 1
        elif name == _MAIN + "c" and state["column"] < MAX_TABLE_COLUMNS:
            value = _cell_value(cell, "".join(text), shared, formats, date1904)
            if value:
                row[state["column"]] = value
        elif name == _MAIN + "row" and row:
            rows.add(state["line"], [row.get(index, "") for index in range(max(row) + 1)])

    def chars(data: str) -> None:
        if state["collect"]:
            text.append(data)

    _parse(archive, sheet, start, end, chars)
    return tuple(rows.rows)


def _column_index(letters: str) -> int:
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _cell_value(
    attrs: dict[str, str], raw: str, shared: list[str], formats: list[_Kind], date1904: bool
) -> str:
    kind = attrs.get("t", "n")
    if kind == "s":
        return shared[int(raw)] if raw.strip() else ""
    if kind in ("str", "inlineStr", "d"):
        return raw
    if kind == "b":
        return "TRUE" if raw.strip() == "1" else "FALSE"
    if kind == "e" or not raw.strip():
        return ""
    number = float(raw)
    style = int(attrs.get("s", "0"))
    fmt = formats[style] if 0 <= style < len(formats) else _Kind.PLAIN
    if fmt is _Kind.PLAIN:
        return str(int(number)) if number.is_integer() else repr(number)
    seconds = round(number * 86400)
    if fmt is _Kind.ELAPSED:
        hours, rest = divmod(abs(seconds), 3600)
        minutes, secs = divmod(rest, 60)
        sign = "-" if seconds < 0 else ""
        return f"{sign}{hours}:{minutes:02d}" + (f":{secs:02d}" if secs else "")
    base = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)  # noqa: DTZ001
    moment = base + timedelta(seconds=seconds)
    if fmt is _Kind.TIME and number < 1:
        return moment.time().isoformat()
    if fmt is _Kind.DATE and seconds % 86400 == 0:
        return moment.date().isoformat()
    return moment.isoformat()
