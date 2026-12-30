"""Текст ячейки Excel кусками (spec 0077 §5.2, #1926): у куска `x:r` со своими свойствами —
свой вид.

Зачёркнутая часть ячейки — «~~100 000~~ 120 000» — в просмотре остаётся зачёркнутой: склеенная
в «100 000 120 000», она показала бы бухгалтерии неверную сумму. Исполняется только в дочернем
процессе песочницы (`office_view.read_office`).
"""

from __future__ import annotations

from dataclasses import dataclass

from hospitality.platform.office_view import GridCell, TextRun

type _Look = tuple[bool, bool]  # жирный, зачёркнутый


@dataclass(frozen=True, slots=True)
class Piece:
    """Кусок текста ячейки; `look` None — свойств у куска нет, вид — как у ячейки."""

    text: str
    look: _Look | None


type CellText = str | tuple[Piece, ...]


class RichText:
    """Текст строки или ячейки: куски `x:t` без подсказок чтения `x:rPh`; у кусков `x:r` со своими
    свойствами — их жирность и зачёркивание."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._looks: list[_Look | None] = []
        self._open = 0
        self._phonetic = 0
        self._run = False
        self._look: _Look | None = None
        self._properties = False

    def clear(self) -> None:
        self._parts.clear()
        self._looks.clear()

    def start(self, name: str, attrs: dict[str, str]) -> None:
        if name in {"x:t", "x:v"}:
            self._open += 1
        elif name == "x:rPh":
            self._phonetic += 1
        elif name == "x:r":
            self._run, self._look = True, None
        elif name == "x:rPr" and self._run:
            self._properties, self._look = True, (False, False)
        elif name in {"x:b", "x:strike"} and self._properties and self._look:
            on = attrs.get("val", "1").lower() not in {"0", "false"}
            bold, strike = self._look
            self._look = (on, strike) if name == "x:b" else (bold, on)

    def end(self, name: str) -> None:
        if name in {"x:t", "x:v"}:
            self._open -= 1
        elif name == "x:rPh":
            self._phonetic -= 1
        elif name == "x:r":
            self._run, self._look = False, None
        elif name == "x:rPr":
            self._properties = False

    def chars(self, text: str) -> None:
        if self._open and not self._phonetic:
            self._parts.append(text)
            self._looks.append(self._look if self._run else None)

    def value(self) -> str:
        return "".join(self._parts)

    def pieces(self) -> tuple[Piece, ...] | None:
        """Куски со своим видом; ни у одного своего вида нет — None: вид у всей ячейки один."""
        if all(look is None for look in self._looks):
            return None
        return tuple(Piece(text, look) for text, look in zip(self._parts, self._looks, strict=True))


def set_text(cell: GridCell, value: CellText, *, bold: bool, strike: bool) -> None:
    """Текст ячейки; куски разного вида — каждый своим, соседние одного вида — вместе."""
    if isinstance(value, str):
        cell.text = value
        return
    runs: list[TextRun] = []
    for piece in value:
        bold, strike = piece.look or (bold, strike)
        if runs and (runs[-1].bold, runs[-1].strike) == (bold, strike):
            runs[-1].text += piece.text
        else:
            runs.append(TextRun(text=piece.text, bold=bold, strike=strike))
    cell.text = "".join(run.text for run in runs)
    if len(runs) == 1:
        cell.bold, cell.strike = runs[0].bold, runs[0].strike
    else:
        cell.runs = runs
