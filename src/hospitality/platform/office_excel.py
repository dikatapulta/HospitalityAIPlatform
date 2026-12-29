"""Книга Excel для просмотра (spec 0077 §5.2, #1911): листы таблицами со значениями, как их видно
в Excel, — числа, даты и проценты в своём формате, у формул — результат, сохранённый в файле.

`file_table.py` читает другое: первый лист для загрузки данных, без форматов и объединений.
Скрытые листы, строки и столбцы не показаны, но названы в `gaps`, если в них есть значения; там
же — диаграммы, картинки, надписи, примечания и формулы без результата. Пустые строки и столбцы
подряд сжимаются до одного: пропуск виден по номерам строк и буквам столбцов.

Исполняется только в дочернем процессе песочницы (`office_view.read_office`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final
from xml.etree.ElementTree import Element

from hospitality.platform.office_grid import Grid, Place, column_letters, some
from hospitality.platform.office_numbers import BUILTIN, GENERAL, show_number
from hospitality.platform.office_parts import (
    BrokenPartError,
    OfficeParts,
    TooBigError,
    alternative,
    number,
)
from hospitality.platform.office_view import (
    MAX_NODES,
    Budget,
    GapKind,
    Gaps,
    GridCell,
    OfficeDocument,
    OfficeFile,
    Sheet,
)

NO_RESULT: Final = "не посчитано"
_MAX_COLUMN: Final = 16_384
_MAX_ROW: Final = 1_048_576
_REFERENCE: Final = re.compile(r"\$?([A-Z]{1,3})\$?(\d{1,7})")
_ERRORS: Final = {
    "#DIV/0!": "#ДЕЛ/0!", "#N/A": "#Н/Д", "#NAME?": "#ИМЯ?", "#NULL!": "#ПУСТО!",
    "#NUM!": "#ЧИСЛО!", "#REF!": "#ССЫЛКА!", "#VALUE!": "#ЗНАЧ!",
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class _Style:
    code: str | None  # код формата; None — денежный формат, который знает только сам Excel
    bold: bool
    strike: bool


def read_book(parts: OfficeParts, main: str, root: Element) -> OfficeFile:
    return _Book(parts, main, root).read()


class _Book:
    def __init__(self, parts: OfficeParts, main: str, root: Element) -> None:
        self._parts = parts
        self._main = main
        self._root = root
        settings = root.find("x:workbookPr")
        date1904 = settings.get("date1904", "") if settings is not None else ""
        self._date1904 = date1904.lower() in {"1", "true"}
        styles = parts.related(main, "styles")
        self._styles = _read_styles(parts.tree(styles)) if styles else []
        self._strings = self._shared_strings()
        self._budget = Budget()
        self._gaps = Gaps(self._budget)

    def read(self) -> OfficeFile:
        links = self._parts.links(self._main)
        sheets: list[Sheet] = []
        hidden: list[str] = []
        for item in self._root.iter("x:sheet"):
            name = item.get("name", "")
            link = links.get(item.get("r:id", ""))
            if item.get("state", "visible") != "visible":
                hidden.append(f"«{name}»")
            elif link is None:
                raise BrokenPartError("sheet without a part")
            elif link.kind == "chartsheet":
                self._gaps.add(GapKind.CHART_SHEET, sheet=name)
            else:
                sheets.append(self._sheet(name, link.target))
        if hidden:
            self._gaps.add(GapKind.HIDDEN_SHEET, count=len(hidden), detail=some(hidden))
        document = OfficeDocument(kind="excel", sheets=sheets, gaps=self._gaps.list())
        return OfficeFile(document, ())

    def _shared_strings(self) -> list[str]:
        part = self._parts.related(self._main, "sharedStrings")
        strings: list[str] = []
        if part is None:
            return strings
        text = _Text()

        def start(name: str, _attrs: dict[str, str]) -> None:
            if name == "x:si":
                text.clear()
            text.start(name)

        def end(name: str) -> None:
            text.end(name)
            if name == "x:si":
                strings.append(text.value())

        self._parts.stream(part, start, end, text.chars)
        return strings

    # --- Лист -------------------------------------------------------------------

    def _sheet(self, name: str, part: str) -> Sheet:
        self._budget.take(1, len(name))
        grid = Grid()
        reader = _SheetReader(self, grid)
        self._parts.stream(part, reader.start, reader.end, reader.text.chars)
        self._note_gaps(name, part, grid)
        return grid.lay_out(name, self._gaps, self._budget)

    def shared(self, at: str) -> str:
        return self._strings[int(at)] if at.strip() else ""

    def style(self, at: str) -> _Style:
        place = number(at)
        plain = _Style(GENERAL, bold=False, strike=False)
        return self._styles[place] if 0 <= place < len(self._styles) else plain

    def show(self, raw: float, code: str | None) -> tuple[str, bool]:
        """Число в формате ячейки и удалось ли показать формат."""
        shown = show_number(raw, code or "#,##0.00", date1904=self._date1904)
        if shown is None:
            return show_number(raw, GENERAL) or "", False
        return shown, code is not None

    def take(self, grid: Grid, chars: int) -> None:
        """Текст — в общий предел, а ячейки посчитает раскладка: здесь только рано остановиться."""
        self._budget.take(0, chars)
        if len(grid.cells) > MAX_NODES:
            raise TooBigError("too many cells")

    def _note_gaps(self, name: str, part: str, grid: Grid) -> None:
        for kind, places in (
            (GapKind.NO_RESULT, grid.no_result),
            (GapKind.NUMBER_FORMAT, grid.no_format),
            (GapKind.HIDDEN_VALUE, grid.invisible),
        ):
            if places:
                self._gaps.add(kind, count=len(places), sheet=name, detail=some(places))
        links = self._parts.links(part)
        for link_id in grid.drawings:
            if link := links.get(link_id):
                self._drawing(self._parts.tree(link.target), name)
        for link in links.values():
            if link.kind == "comments":
                count = sum(1 for _ in self._parts.tree(link.target).iter("x:comment"))
                if count:
                    self._gaps.add(GapKind.COMMENT, count=count, sheet=name)

    def _drawing(self, node: Element, sheet: str) -> None:
        for item in node:
            if item.tag == "mc:AlternateContent":
                if (branch := alternative(item)) is not None:
                    self._drawing(branch, sheet)
            elif item.tag == "xdr:pic":
                self._gaps.add(GapKind.PICTURE, sheet=sheet)
            elif item.tag in {"c:chart", "cx:chart"}:
                self._gaps.add(GapKind.CHART, sheet=sheet)
            elif item.tag == "dgm:relIds":
                self._gaps.add(GapKind.DIAGRAM, sheet=sheet)
            elif item.tag in {"xdr:sp", "xdr:cxnSp"}:
                speaking = any((text.text or "").strip() for text in item.iter("a:t"))
                self._gaps.add(GapKind.TEXT_BOX if speaking else GapKind.SHAPE, sheet=sheet)
            else:
                self._drawing(item, sheet)


class _Text:
    """Текст строки или ячейки: куски `x:t` без подсказок чтения `x:rPh`."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._open = 0
        self._phonetic = 0

    def clear(self) -> None:
        self._parts.clear()

    def start(self, name: str) -> None:
        if name in {"x:t", "x:v"}:
            self._open += 1
        elif name == "x:rPh":
            self._phonetic += 1

    def end(self, name: str) -> None:
        if name in {"x:t", "x:v"}:
            self._open -= 1
        elif name == "x:rPh":
            self._phonetic -= 1

    def chars(self, text: str) -> None:
        if self._open and not self._phonetic:
            self._parts.append(text)

    def value(self) -> str:
        return "".join(self._parts)


class _SheetReader:
    """Ячейки, объединения и скрытое одного листа — потоком, без дерева."""

    def __init__(self, book: _Book, grid: Grid) -> None:
        self._book = book
        self._grid = grid
        self._row = 0
        self._column = 0
        self._cell: dict[str, str] = {}
        self._formula = False
        self.text = _Text()

    def start(self, name: str, attrs: dict[str, str]) -> None:
        grid = self._grid
        self.text.start(name)
        if name == "x:c":
            self._cell, self._formula = attrs, False
            self.text.clear()
            place = _parse_reference(attrs.get("r", ""))
            self._row, self._column = place or (self._row, self._column + 1)
        elif name == "x:f":
            self._formula = True
        elif name == "x:row":
            self._row, self._column = number(attrs.get("r"), self._row + 1), 0
            if _hidden(attrs, "ht"):
                grid.hidden_rows.add(self._row)
        elif name == "x:col" and _hidden(attrs, "width"):
            grid.hidden_columns.append((number(attrs.get("min")), number(attrs.get("max"))))
        elif name == "x:mergeCell":
            first, _, last = attrs.get("ref", "").partition(":")
            start, end = _parse_reference(first), _parse_reference(last)
            if start and end:
                grid.merges.append((*start, *end))
        elif name == "x:drawing":
            grid.drawings.append(attrs.get("r:id", ""))

    def end(self, name: str) -> None:
        self.text.end(name)
        if name != "x:c":
            return
        raw, kind = self.text.value(), self._cell.get("t", "n")
        style = self._book.style(self._cell.get("s", ""))
        place = f"{column_letters(self._column)}{self._row}"
        cell = GridCell(text=raw, bold=style.bold, strike=style.strike)
        if kind == "s":
            cell.text = self._book.shared(raw)
        elif kind == "b":
            cell.text = {"1": "ИСТИНА", "0": "ЛОЖЬ"}.get(raw.strip(), "")
        elif kind == "e":
            cell.text = _ERRORS.get(raw.strip(), raw)
        elif kind == "n" and raw.strip():
            cell.number = True
            cell.text, shown = self._book.show(float(raw), style.code)
            if not shown:
                self._grid.no_format.append(place)
            if not cell.text.strip() and float(raw):  # нули прячут и в обычных таблицах
                self._grid.invisible.append(place)
        if self._formula and kind not in {"str", "s"} and not raw.strip():
            self._grid.no_result.append(place)
            cell = GridCell(text=NO_RESULT, note=True)
        if cell.text.strip():
            self._book.take(self._grid, len(cell.text))
            self._grid.cells[self._row, self._column] = cell


def _hidden(attrs: dict[str, str], size: str) -> bool:
    return attrs.get("hidden", "0").lower() in {"1", "true"} or attrs.get(size) == "0"


def _parse_reference(text: str) -> Place | None:
    match = _REFERENCE.fullmatch(text)
    if match is None:
        return None
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - ord("A") + 1
    row = int(match[2])
    return (row, column) if 0 < row <= _MAX_ROW and column <= _MAX_COLUMN else None


def _read_styles(root: Element) -> list[_Style]:
    """Вид ячейки по номеру стиля: формат числа, жирный и зачёркнутый шрифт."""
    codes = {number(item.get("numFmtId")): item.get("formatCode") for item in root.iter("x:numFmt")}
    fonts = root.find("x:fonts")
    looks = [
        (_font_is(font, "x:b"), _font_is(font, "x:strike"))
        for font in (fonts if fonts is not None else [])
    ]
    formats = root.find("x:cellXfs")
    styles: list[_Style] = []
    for item in formats if formats is not None else []:
        code_id, font_id = number(item.get("numFmtId")), number(item.get("fontId"))
        code = codes.get(code_id) or BUILTIN.get(code_id)
        if code is None and (27 <= code_id <= 36 or 50 <= code_id <= 58):
            code = BUILTIN[14]
        bold, strike = looks[font_id] if 0 <= font_id < len(looks) else (False, False)
        styles.append(_Style(code, bold, strike))
    return styles


def _font_is(font: Element, name: str) -> bool:
    found = font.find(name)
    return found is not None and found.get("val", "1").lower() not in {"0", "false"}
