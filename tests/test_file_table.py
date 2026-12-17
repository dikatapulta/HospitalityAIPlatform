"""Таблица из загруженного файла: CSV и XLSX в строки ячеек (`platform/file_table.py`).

Книги XLSX собираются здесь же: текстовые — общим писателем `integrations/accounting/xlsx.py`,
с датами и форматами — `_book` руками, как их пишет Excel.
"""

from __future__ import annotations

import io
import json
import tracemalloc
import zipfile
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from hospitality.integrations.accounting.xlsx import Cell, build_sheet, build_xlsx
from hospitality.platform import file_sandbox, file_table
from hospitality.platform.file_content import DOCUMENT_MAX_BYTES
from hospitality.platform.file_sandbox import (
    SandboxFailedError,
    _table_from_child,
    read_table_isolated,
)
from hospitality.platform.file_table import TableError, TableProblem, TableRow, read_table

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _book(
    rows_xml: str,
    *,
    shared: list[str] | None = None,
    formats: dict[int, str] | None = None,
    styles: list[int] | None = None,
    date1904: bool = False,
    doctype: str = "",
) -> bytes:
    """Книга из одного листа: `rows_xml` — содержимое `sheetData`, `styles` — numFmtId по `s`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}">'
            f'<workbookPr date1904="{int(date1904)}"/>'
            '<sheets><sheet name="Отметки" sheetId="1" r:id="rId7"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{_PKG}">'
            '<Relationship Id="rId7" Type="worksheet" Target="worksheets/data.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/worksheets/data.xml",
            f'{doctype}<worksheet xmlns="{_MAIN}"><sheetData>{rows_xml}</sheetData></worksheet>',
        )
        if shared is not None:
            items = "".join(f"<si><t>{text}</t></si>" for text in shared)
            archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{_MAIN}">{items}</sst>')
        if styles is not None:
            codes = "".join(
                f'<numFmt numFmtId="{number}" formatCode="{code}"/>'
                for number, code in (formats or {}).items()
            )
            xfs = "".join(f'<xf numFmtId="{number}"/>' for number in styles)
            archive.writestr(
                "xl/styles.xml",
                f'<styleSheet xmlns="{_MAIN}"><numFmts>{codes}</numFmts>'
                f'<cellStyleXfs><xf numFmtId="14"/></cellStyleXfs>'
                f"<cellXfs>{xfs}</cellXfs></styleSheet>",
            )
    return buffer.getvalue()


_EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=UTC)
_MAC_EPOCH = datetime(1904, 1, 1, tzinfo=UTC)


def _serial(moment: datetime, *, base: datetime = _EXCEL_EPOCH) -> float:
    """Число Excel для момента: дни от начала системы дат, время — долей суток."""
    return (moment - base).total_seconds() / 86400


def _cells(rows: tuple[TableRow, ...]) -> list[tuple[str, ...]]:
    return [row.cells for row in rows]


# --- CSV ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        "ID,Время\n17,09:00\n".encode(),
        "ID;Время\r\n17;09:00\r\n".encode("utf-8-sig"),
        "ID\tВремя\n17\t09:00\n".encode("utf-16"),
        "ID;Время\n17;09:00\n".encode("cp1251"),
    ],
    ids=["utf8-comma", "utf8-bom-semicolon", "utf16-tab", "cp1251"],
)
def test_csv_encodings_and_delimiters(data: bytes) -> None:
    assert _cells(read_table(data)) == [("ID", "Время"), ("17", "09:00")]


def test_csv_rows_keep_file_line_numbers() -> None:
    data = b'Report\n\nID,Note\n17,"two\nlines"\n\n18,x\n'
    assert [(row.line, row.cells) for row in read_table(data)] == [
        (1, ("Report",)),
        (3, ("ID", "Note")),
        (4, ("17", "two\nlines")),
        (7, ("18", "x")),
    ]


def test_csv_cells_and_columns_are_capped() -> None:
    columns = file_table.MAX_TABLE_COLUMNS + 8
    wide = ",".join(str(index) for index in range(columns)) + "\n" + "x" * 500 + "\n"
    first, second = read_table(wide.encode())
    assert len(first.cells) == file_table.MAX_TABLE_COLUMNS
    assert second.cells == ("x" * file_table.MAX_CELL_CHARS,)


@pytest.mark.parametrize(
    "data",
    [b"ID,Time\n17,\x0009:00\n", b"\xd0\xcf\x11\xe0 old excel", b"\x98\x98\xff\xfe-not-text"],
    ids=["nul", "xls", "binary"],
)
def test_unreadable_files_are_format_errors(data: bytes) -> None:
    with pytest.raises(TableError) as error:
        read_table(data)
    assert error.value.problem is TableProblem.FORMAT


def test_too_many_rows_names_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_table, "MAX_TABLE_ROWS", 2)
    with pytest.raises(TableError) as error:
        read_table(b"a\nb\nc\n")
    assert (error.value.problem, error.value.line) == (TableProblem.SIZE, 3)


def test_trailing_empty_cells_are_dropped_and_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_table, "MAX_TABLE_CELLS", 5)
    assert _cells(read_table(b"a,,b,,,,,,\nc,d,,,,\n")) == [("a", "", "b"), ("c", "d")]
    with pytest.raises(TableError) as error:
        read_table(b"a,,b,,,,,,\nc,d,,,,\ne\n")
    assert (error.value.problem, error.value.line) == (TableProblem.SIZE, 3)


def test_too_many_chars_names_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_table, "MAX_TABLE_CHARS", 5)
    with pytest.raises(TableError) as error:
        read_table(b"abc\nde\nf\n")
    assert (error.value.problem, error.value.line) == (TableProblem.SIZE, 3)


# --- XLSX -----------------------------------------------------------------------


def test_xlsx_text_and_numbers_from_the_common_writer() -> None:
    text = build_xlsx("Отметки", [["ID", "Имя"], ["17", "Айгерим"]], widths=[8, 20])
    assert _cells(read_table(text)) == [("ID", "Имя"), ("17", "Айгерим")]
    numbers = build_sheet("Итоги", [[Cell(Decimal("17")), Cell(Decimal("176.5"))]], widths=[8, 8])
    assert _cells(read_table(numbers)) == [("17", "176.5")]


def test_xlsx_dates_times_and_durations_follow_the_cell_format() -> None:
    moment = datetime(2026, 12, 1, 9, 0, 30, tzinfo=UTC)
    rows = (
        '<row r="2">'
        f'<c r="A2" s="1"><v>{_serial(moment)}</v></c>'
        f'<c r="B2" s="2"><v>{_serial(datetime(2026, 12, 1, tzinfo=UTC))}</v></c>'
        '<c r="C2" s="3"><v>0.375</v></c>'
        '<c r="D2" s="4"><v>7.354166666666667</v></c>'
        f'<c r="E2" s="5"><v>{_serial(moment)}</v></c>'
        '<c r="F2" s="0"><v>17</v></c>'
        "</row>"
    )
    book = _book(
        rows,
        formats={164: "dd.mm.yyyy hh:mm:ss", 165: "[h]:mm"},
        styles=[0, 22, 14, 20, 165, 164],
    )
    (row,) = read_table(book)
    assert row.line == 2
    assert row.cells == (
        "2026-12-01T09:00:30",
        "2026-12-01",
        "09:00:00",
        "176:30",
        "2026-12-01T09:00:30",
        "17",
    )


def test_xlsx_1904_date_system() -> None:
    serial = _serial(datetime(2026, 12, 1, 9, 0, tzinfo=UTC), base=_MAC_EPOCH)
    book = _book(
        f'<row r="1"><c r="A1" s="1"><v>{serial}</v></c></row>', styles=[0, 22], date1904=True
    )
    assert _cells(read_table(book)) == [("2026-12-01T09:00:00",)]


def test_xlsx_cell_kinds_and_gaps() -> None:
    rows = (
        '<row r="1"><c r="A1" t="s"><v>1</v></c><c r="C1" t="inlineStr"><is><t>вход</t></is></c>'
        '<c r="D1" t="b"><v>1</v></c><c r="E1" t="e"><v>#N/A</v></c>'
        '<c r="F1" t="str"><f>A1</f><v>calc</v></c></row>'
        '<row r="5"><c><v>1.5</v></c><c><v>2</v></c></row>'
    )
    assert [(row.line, row.cells) for row in read_table(_book(rows, shared=["ID", "17"]))] == [
        (1, ("17", "", "вход", "TRUE", "", "calc")),
        (5, ("1.5", "2")),
    ]


@pytest.mark.parametrize(
    "data",
    [
        b"PK\x03\x04 broken archive",
        _book('<row r="1"><c><v>1</v></c></row>', doctype="<!DOCTYPE x [<!ENTITY a 'b'>]>"),
        _book('<row r="1"><c t="s"><v>5</v></c></row>', shared=["only one"]),
    ],
    ids=["zip", "dtd", "shared-index"],
)
def test_broken_xlsx_is_a_format_error(data: bytes) -> None:
    with pytest.raises(TableError) as error:
        read_table(data)
    assert error.value.problem is TableProblem.FORMAT


def test_xlsx_part_over_the_ceiling_is_a_size_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_table, "_PART_MAX_BYTES", 200)
    rows = "".join(f'<row r="{n}"><c><v>{n}</v></c></row>' for n in range(1, 50))
    with pytest.raises(TableError) as error:
        read_table(_book(rows))
    assert error.value.problem is TableProblem.SIZE


# --- Песочница ------------------------------------------------------------------


async def test_isolated_read_matches_in_process_read() -> None:
    book = build_xlsx("Отметки", [["ID", "Время"], ["17", "09:00"]], widths=[8, 8])
    assert await read_table_isolated(book) == read_table(book)


async def test_isolated_read_passes_the_problem_and_line() -> None:
    with pytest.raises(TableError) as error:
        await read_table_isolated(b"ID,Time\n17,\x0009:00\n")
    assert (error.value.problem, error.value.line) == (TableProblem.FORMAT, None)


async def test_file_over_ten_megabytes_is_refused_before_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_child(operation: str, data: bytes) -> None:
        raise AssertionError("child must not start")

    monkeypatch.setattr(file_sandbox, "_run_child", no_child)
    with pytest.raises(TableError) as error:
        await read_table_isolated(b"x" * (DOCUMENT_MAX_BYTES + 1))
    assert error.value.problem is TableProblem.SIZE


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        json.dumps({"rows": []}).encode(),
        json.dumps([[1, ["a"], "extra"]]).encode(),
        json.dumps([["1", ["a"]]]).encode(),
        json.dumps([[1, [1]]]).encode(),
        json.dumps([[1, ["x" * (file_table.MAX_CELL_CHARS + 1)]]]).encode(),
    ],
)
def test_malformed_child_table_is_not_trusted(body: bytes) -> None:
    with pytest.raises(SandboxFailedError):
        _table_from_child(body)


@pytest.mark.parametrize(
    ("ceiling", "value", "body"),
    [
        ("MAX_TABLE_CELLS", 3, json.dumps([[1, ["a", "b"]], [2, ["c", "d"]]]).encode()),
        ("MAX_TABLE_CHARS", 3, json.dumps([[1, ["ab"]], [2, ["cd"]]]).encode()),
        ("TABLE_ANSWER_MAX_BYTES", 10, json.dumps([[1, ["abcdef"]]]).encode()),
    ],
)
def test_child_table_over_the_ceilings_is_not_trusted(
    monkeypatch: pytest.MonkeyPatch, ceiling: str, value: int, body: bytes
) -> None:
    monkeypatch.setattr(file_sandbox, ceiling, value)
    with pytest.raises(SandboxFailedError):
        _table_from_child(body)


def test_worst_table_under_the_ceilings_keeps_parent_memory_small() -> None:
    """sec#53: худшая по числу объектов таблица в потолках — десятки, а не сотни мегабайт."""
    columns = 5
    rows = file_table.MAX_TABLE_CELLS // columns
    table = [
        [line + 1, [f"ж{line * columns + column}" for column in range(columns)]]
        for line in range(rows)
    ]
    body = json.dumps(table, ensure_ascii=False).encode()
    del table
    tracemalloc.start()
    try:
        parsed = _table_from_child(body)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(parsed) == rows
    assert peak < 120 * 1024 * 1024


async def test_child_killed_on_the_file_is_a_size_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    async def killed(operation: str, data: bytes) -> None:
        raise SandboxFailedError("exit -9: ")

    async def alive() -> None:
        return None

    monkeypatch.setattr(file_sandbox, "_run_child", killed)
    monkeypatch.setattr(file_sandbox, "check_sandbox", alive)
    with pytest.raises(TableError) as error:
        await read_table_isolated(b"ID,Time\n")
    assert error.value.problem is TableProblem.SIZE


async def test_dead_sandbox_is_not_a_verdict_about_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def killed(operation: str, data: bytes) -> None:
        raise SandboxFailedError("exit 1: ")

    monkeypatch.setattr(file_sandbox, "_run_child", killed)
    with pytest.raises(SandboxFailedError):
        await read_table_isolated(b"ID,Time\n")
