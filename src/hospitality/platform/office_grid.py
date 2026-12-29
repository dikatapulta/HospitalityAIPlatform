"""Лист Excel таблицей для экрана (spec 0077 §5.2, #1911): объединения, скрытое и пустое.

Скрытые строки и столбцы убираются, но названы, если в них есть значения. Пустые подряд
сжимаются до одного — пропуск виден по номерам строк и буквам столбцов, как в самом Excel:
лист со значениями в углах иначе вышел бы таблицей в миллионы ячеек.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from hospitality.platform.office_parts import TooBigError
from hospitality.platform.office_view import (
    MAX_NODES,
    Budget,
    GapKind,
    Gaps,
    GridCell,
    GridRow,
    Sheet,
)

_NAMED_MAX: Final = 12  # столько ячеек или промежутков называет строка о пропущенном
type Place = tuple[int, int]  # строка и столбец, оба с 1


@dataclass(slots=True)
class Grid:
    """Лист по ходу разбора: наполняет `office_excel.py`, раскладывает `lay_out`."""

    cells: dict[Place, GridCell] = field(default_factory=dict)
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    hidden_rows: set[int] = field(default_factory=set)
    hidden_columns: list[tuple[int, int]] = field(default_factory=list)
    no_result: list[str] = field(default_factory=list)
    no_format: list[str] = field(default_factory=list)
    invisible: list[str] = field(default_factory=list)
    drawings: list[str] = field(default_factory=list)

    def lay_out(self, name: str, gaps: Gaps, budget: Budget) -> Sheet:
        merged = self._place_merges(name, gaps)
        self._drop_hidden(name, gaps)
        rows = _with_spacers({row for row, _ in self.cells}, self._row_shown)
        columns = _with_spacers({column for _, column in self.cells}, self._column_shown)
        if len(rows) * len(columns) > MAX_NODES:
            raise TooBigError("grid over the ceiling")
        budget.take(len(rows) * len(columns))
        covered: set[Place] = set()
        for (row, column), (bottom, right) in merged.items():
            if (cell := self.cells.get((row, column))) is None:
                continue
            down = rows[bisect_left(rows, row) : bisect_right(rows, bottom)]
            across = columns[bisect_left(columns, column) : bisect_right(columns, right)]
            cell.rows, cell.cols = len(down), len(across)
            covered |= {(at_row, at) for at_row in down for at in across} - {(row, column)}
        return Sheet(
            name=name,
            columns=[column_letters(at) for at in columns],
            rows=[GridRow(number=row, cells=self._row(row, columns, covered)) for row in rows],
        )

    def _row(self, row: int, columns: list[int], covered: set[Place]) -> list[str | GridCell]:
        cells = [self.cells.get((row, at)) for at in columns if (row, at) not in covered]
        filled = [cell for cell in cells if cell is not None]
        if len(cells) == len(columns) and filled == cells[:1] and _is_title(filled[0]):
            # Заголовок над таблицей: Excel пускает его поверх пустых ячеек справа.
            filled[0].cols = len(columns)
            return [_compact(filled[0])]
        return [_compact(cell) for cell in cells]

    def _row_shown(self, row: int) -> bool:
        return row not in self.hidden_rows

    def _column_shown(self, column: int) -> bool:
        return not any(first <= column <= last for first, last in self.hidden_columns)

    def _place_merges(self, sheet: str, gaps: Gaps) -> dict[Place, Place]:
        """Объединённые области со значением: место показа → правый нижний угол.

        Excel показывает значение в видимой части области, даже если скрыт её первый столбец.
        """
        columns_of: dict[int, list[int]] = {}
        for row, column in sorted(self.cells):
            columns_of.setdefault(row, []).append(column)
        rows = list(columns_of)
        merged: dict[Place, Place] = {}
        for top, left, bottom, right in self.merges:
            anchor = self.cells.pop((top, left), None)
            under = 0
            for row in rows[bisect_left(rows, top) : bisect_right(rows, bottom)]:
                columns = columns_of[row]
                for column in columns[bisect_left(columns, left) : bisect_right(columns, right)]:
                    under += self.cells.pop((row, column), None) is not None
            if under:  # значения под объединением не видны и в Excel
                gaps.add(GapKind.HIDDEN_VALUE, count=under, sheet=sheet)
            if anchor is None:
                continue
            row = next(filter(self._row_shown, range(top, bottom + 1)), top)
            column = next(filter(self._column_shown, range(left, right + 1)), left)
            self.cells[row, column] = anchor
            merged[row, column] = (bottom, right)
        return merged

    def _drop_hidden(self, sheet: str, gaps: Gaps) -> None:
        rows = {row for row, _ in self.cells if not self._row_shown(row)}
        columns = {
            column
            for column in {at for row, at in self.cells if row not in rows}
            if not self._column_shown(column)
        }
        self.cells = {
            (row, column): cell
            for (row, column), cell in self.cells.items()
            if row not in rows and column not in columns
        }
        if rows:
            detail = some(_spans(rows, str))
            gaps.add(GapKind.HIDDEN_ROWS, count=len(rows), sheet=sheet, detail=detail)
        if columns:
            detail = some(_spans(columns, column_letters))
            gaps.add(GapKind.HIDDEN_COLUMNS, count=len(columns), sheet=sheet, detail=detail)


def column_letters(column: int) -> str:
    out = ""
    while column > 0:
        column, rest = divmod(column - 1, 26)
        out = chr(ord("A") + rest) + out
    return out


def some(names: list[str]) -> str:
    more = len(names) - _NAMED_MAX
    return ", ".join(names[:_NAMED_MAX]) + (f" и ещё {more}" if more > 0 else "")


def _with_spacers(filled: set[int], shown: Callable[[int], bool]) -> list[int]:
    """Строки или столбцы со значениями; на месте пустых подряд — один пустой."""
    out: list[int] = []
    for at in sorted(filled):
        if out and at > out[-1] + 1 and shown(out[-1] + 1):
            out.append(out[-1] + 1)
        out.append(at)
    return out


def _spans(numbers: set[int], label: Callable[[int], str]) -> list[str]:
    """«5–8», «12» — подряд идущие вместе."""
    spans: list[list[int]] = []
    for at in sorted(numbers):
        if spans and at == spans[-1][1] + 1:
            spans[-1][1] = at
        else:
            spans.append([at, at])
    return [label(a) if a == b else f"{label(a)}–{label(b)}" for a, b in spans]


def _is_title(cell: GridCell) -> bool:
    return not cell.number and cell.cols == cell.rows == 1


def _compact(cell: GridCell | None) -> str | GridCell:
    """Простая ячейка — одной строкой: их в листе десятки тысяч."""
    if cell is None:
        return ""
    return cell.text if cell == GridCell(text=cell.text) else cell
