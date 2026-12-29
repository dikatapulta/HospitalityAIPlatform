"""Документ Word для просмотра (spec 0077 §5.2, #1911): абзацы, заголовки, списки с номерами,
таблицы, выделения, картинки, колонтитулы и сноски по порядку документа.

Непринятые правки показываются обе — добавленное и удалённое; надпись — рамкой за своим абзацем.
Диаграмма, фигура, примечание, скрытый текст и картинка чужого формата попадают в `gaps`.
Незнакомый элемент разбирается насквозь: пропавший без следа текст хуже лишнего.

Исполняется только в дочернем процессе песочницы (`office_view.read_office`).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final, Literal
from xml.etree.ElementTree import Element

from hospitality.platform.file_content import FileRejectedError, reencode_image
from hospitality.platform.office_parts import (
    BrokenPartError,
    OfficeParts,
    TooBigError,
    alternative,
    is_on,
    number,
)
from hospitality.platform.office_styles import Lists, Styles, child, symbol, to_roman, value
from hospitality.platform.office_view import (
    IMAGES_MAX_BYTES,
    MAX_IMAGES,
    Block,
    Budget,
    Frame,
    GapKind,
    Gaps,
    OfficeDocument,
    OfficeFile,
    Paragraph,
    Table,
    TableCell,
    TextRun,
)

HEADERS: Final = {
    ("w:headerReference", "default"): "Верхний колонтитул",
    ("w:headerReference", "first"): "Верхний колонтитул первой страницы",
    ("w:headerReference", "even"): "Верхний колонтитул чётных страниц",
    ("w:footerReference", "default"): "Нижний колонтитул",
    ("w:footerReference", "first"): "Нижний колонтитул первой страницы",
    ("w:footerReference", "even"): "Нижний колонтитул чётных страниц",
}
TEXT_BOX: Final = "Надпись"
FOOTNOTES: Final = "Сноски"
ENDNOTES: Final = "Концевые сноски"
NO_PICTURE: Final = "картинка не показана"
NO_SYMBOL: Final = "▯"
# Лист A4 на экране — около 800 точек; вдвое больше — для чётких мелких надписей на снимке.
_IMAGE_SIDE_PX: Final = 1600
_IMAGE_SOURCE_MAX_BYTES: Final = 20 * 1024 * 1024
_EMU_PER_PX: Final = 9525
# Надпись в таблице в надписи — предел честного документа; глубже ответ не прочтёт родитель.
_MAX_NESTING: Final = 16
type _Change = Literal["", "ins", "del"]
_ALIGN: Final[dict[str, Literal["", "center", "right"]]] = {
    "center": "center",
    "right": "right",
    "end": "right",
}
_INSERTED: Final = frozenset({"w:ins", "w:moveTo"})
_DELETED: Final = frozenset({"w:del", "w:moveFrom"})
_PLAIN: Final = {"w:tab": "\t", "w:ptab": "\t", "w:br": "\n", "w:cr": "\n", "w:noBreakHyphen": "‑"}
# Код поля, а не его результат, и пометки без своего вида.
_SILENT: Final = frozenset(
    {"w:instrText", "w:delInstrText", "w:sectPr", "w:tblGrid", "w:rt", "w:annotationRef"}
)
_VML_SHAPES: Final = frozenset(
    {"v:shape", "v:rect", "v:roundrect", "v:oval", "v:line", "v:polyline", "v:arc", "v:curve"}
)
_NOTES: Final = {"w:footnoteReference": "footnotes", "w:endnoteReference": "endnotes"}


@dataclass(slots=True)
class _Line:
    """Абзац по ходу разбора: куски текста и то, что встанет за ним, — надписи."""

    style: str = ""
    runs: list[TextRun] = field(default_factory=list)
    after: list[Block] = field(default_factory=list)


def read_document(parts: OfficeParts, main: str, root: Element) -> OfficeFile:
    return _Document(parts, main).read(root)


class _Document:
    def __init__(self, parts: OfficeParts, main: str) -> None:
        self._parts = parts
        self._main = main
        self._styles = Styles(self._tree("styles"))
        self._lists = Lists(self._tree("numbering"), self._styles)
        self._budget = Budget()
        self._gaps = Gaps(self._budget)
        self._images: list[bytes] = []
        self._pictures: dict[str, int | None] = {}  # часть → место среди картинок
        self._notes: dict[str, list[str]] = {"footnotes": [], "endnotes": []}
        self._nesting = 0
        self._part = main  # чьи связи сейчас читаются: у колонтитула они свои

    def _tree(self, kind: str) -> Element | None:
        part = self._parts.related(self._main, kind)
        return self._parts.tree(part) if part else None

    def read(self, root: Element) -> OfficeFile:
        body = self._blocks(root)
        above, below = self._margins(root)
        blocks = [*above, *body, *self._note_frames(), *below]
        document = OfficeDocument(kind="word", blocks=blocks, gaps=self._gaps.list())
        return OfficeFile(document, tuple(self._images))

    # --- Части вокруг основного текста ------------------------------------------

    def _margins(self, root: Element) -> tuple[list[Block], list[Block]]:
        """Колонтитулы, которые Word показывает: каждый — один раз, сколько бы ни было разделов."""
        even = child(self._tree("settings"), "w:evenAndOddHeaders")
        frames: dict[str, list[Block]] = {"w:headerReference": [], "w:footerReference": []}
        for section in root.iter("w:sectPr"):
            shown = {"default"}
            shown |= {"first"} if is_on(section.find("w:titlePg")) else set()
            shown |= {"even"} if is_on(even) else set()
            for item in section:
                kind = item.get("w:type", "default")
                if item.tag not in frames or kind not in shown:
                    continue
                blocks = self._other_part(item.get("r:id", ""))
                frame = Frame(type="frame", title=HEADERS[item.tag, kind], blocks=blocks)
                same = [old.blocks for old in frames[item.tag] if isinstance(old, Frame)]
                if blocks and blocks not in same:
                    frames[item.tag].append(frame)
        return frames["w:headerReference"], frames["w:footerReference"]

    def _other_part(self, link_id: str) -> list[Block]:
        link = self._parts.links(self._main).get(link_id)
        if link is None:
            return []
        self._part = link.target
        try:
            return self._blocks(self._parts.tree(link.target))
        finally:
            self._part = self._main

    def _note_frames(self) -> Iterator[Block]:
        for kind, title in (("footnotes", FOOTNOTES), ("endnotes", ENDNOTES)):
            part = self._parts.related(self._main, kind)
            wanted = self._notes[kind]
            if not wanted or part is None:
                continue
            self._part = part
            notes = {node.get("w:id", ""): node for node in self._parts.tree(part)}
            blocks: list[Block] = []
            for place, note_id in enumerate(wanted, start=1):
                lines = self._blocks(notes[note_id]) if note_id in notes else []
                if lines and isinstance(lines[0], Paragraph):
                    lines[0].marker, lines[0].indent = _note_mark(kind, place), 1
                blocks += lines
            self._part = self._main
            yield Frame(type="frame", title=title, blocks=blocks)

    # --- Абзацы и таблицы -------------------------------------------------------

    def _blocks(self, node: Element) -> list[Block]:
        """Абзацы и таблицы внутри `node`; пустых абзацев подряд — не больше одного."""
        self._nesting += 1
        if self._nesting > _MAX_NESTING:
            raise BrokenPartError("blocks nested too deep")
        blocks: list[Block] = []
        for block in self._walk(node):
            empty = isinstance(block, Paragraph) and not block.runs and not block.marker
            last = blocks[-1] if blocks else None
            if empty and (last is None or (isinstance(last, Paragraph) and not last.runs)):
                continue
            blocks.append(block)
        while blocks and isinstance(last := blocks[-1], Paragraph) and not last.runs:
            if last.marker:
                break
            blocks.pop()
        self._nesting -= 1
        return blocks

    def _walk(self, node: Element) -> Iterator[Block]:
        for item in node:
            if item.tag == "w:p":
                yield from self._paragraph(item)
            elif item.tag == "w:tbl":
                yield self._table(item)
            elif item.tag == "mc:AlternateContent":
                if (branch := alternative(item)) is not None:
                    yield from self._walk(branch)
            elif not _is_properties(item.tag):
                yield from self._walk(item)

    def _paragraph(self, node: Element) -> Iterator[Block]:
        properties = node.find("w:pPr")
        style = self._styles.paragraph_style(properties)
        marker, level = self._lists.marker(properties, style)
        line = _Line(style)
        self._inline(node, line, "")
        words = sum(len(run.text) for run in line.runs)
        self._budget.take(1 + len(line.runs), len(marker) + words)
        if line.runs or marker or not line.after:
            heading = self._styles.heading(properties, style)
            yield Paragraph(
                type="p",
                runs=line.runs,
                level=heading,
                marker=marker,
                indent=0 if heading else min(level, 8),
                align=_ALIGN.get(value(properties, "w:jc"), ""),
            )
        yield from line.after

    def _table(self, node: Element) -> Table:
        self._budget.take(1)
        rows: list[list[TableCell]] = []
        open_cells: dict[int, TableCell] = {}  # столбец → ячейка, которая тянется вниз
        for row in _nested(node, "w:tr"):
            cells: list[TableCell] = []
            skipped = number(value(row, "w:trPr", "w:gridBefore"))
            column = skipped
            if skipped > 0:
                self._budget.take(1)
                cells.append(TableCell(blocks=[], cols=skipped))
            for item in _nested(row, "w:tc"):
                properties = item.find("w:tcPr")
                merge = child(properties, "w:vMerge")
                width = max(number(value(properties, "w:gridSpan"), 1), 1)
                blocks = self._blocks(item)
                self._budget.take(1)
                above = open_cells.get(column)
                if merge is not None and merge.get("w:val") != "restart" and above is not None:
                    above.rows += 1
                    if blocks:  # Word такой текст тоже не показывает
                        self._gaps.add(GapKind.HIDDEN_TEXT)
                else:
                    cell = TableCell(blocks=blocks, cols=width)
                    cells.append(cell)
                    open_cells.pop(column, None)
                    if merge is not None:
                        open_cells[column] = cell
                column += width
            rows.append(cells)
        return Table(type="table", rows=rows)

    # --- Текст ------------------------------------------------------------------

    def _inline(self, node: Element, line: _Line, change: _Change) -> None:
        for item in node:
            if item.tag == "w:r":
                self._run(item, line, change)
            elif item.tag in _INSERTED or item.tag in _DELETED:
                self._gaps.add(GapKind.CHANGES)
                self._inline(item, line, "ins" if item.tag in _INSERTED else "del")
            elif item.tag == "mc:AlternateContent":
                if (branch := alternative(item)) is not None:
                    self._inline(branch, line, change)
            elif item.tag in {"m:oMath", "m:oMathPara"}:
                self._gaps.add(GapKind.EQUATION)
                text = "".join(part.text or "" for part in item.iter("m:t"))
                _append(line, TextRun(text=text), {}, change)
            elif not _is_properties(item.tag):
                self._inline(item, line, change)

    def _run(self, node: Element, line: _Line, change: _Change) -> None:
        properties = node.find("w:rPr")
        flags = self._styles.run_flags(properties, line.style)
        if flags.get("w:vanish"):
            if any((part.text or "").strip() for part in node.iter("w:t")):
                self._gaps.add(GapKind.HIDDEN_TEXT)
            return
        place = value(properties, "w:vertAlign")
        fonts = child(properties, "w:rFonts")
        font = fonts.get("w:ascii", "") if fonts is not None else ""
        for run in self._run_parts(node, line, font):
            run.sup = run.sup or place == "superscript"
            run.sub = place == "subscript"
            _append(line, run, flags, change)

    def _run_parts(self, node: Element, line: _Line, font: str) -> Iterator[TextRun]:
        for item in node:
            tag = item.tag
            if tag in {"w:t", "w:delText"}:
                yield TextRun(text=self._readable(item.text or "", font))
            elif tag in _PLAIN:
                yield TextRun(text=_PLAIN[tag])
            elif tag == "w:sym":
                yield TextRun(text=self._symbol(item))
            elif tag in {"w:drawing", "w:pict", "w:object"}:
                yield from self._drawing(item, line, 0)
            elif tag in _NOTES:
                notes = self._notes[_NOTES[tag]]
                notes.append(item.get("w:id", ""))
                yield TextRun(text=_note_mark(_NOTES[tag], len(notes)), sup=True)
            elif tag == "w:commentReference":
                self._gaps.add(GapKind.COMMENT)
            elif tag == "w:fldChar":
                yield from self._form_field(item)
            elif tag == "mc:AlternateContent":
                if (branch := alternative(item)) is not None:
                    yield from self._run_parts(branch, line, font)
            elif not _is_properties(tag):
                yield from self._run_parts(item, line, font)

    def _readable(self, text: str, font: str) -> str:
        """Текст без знаков, у которых рисунок есть только в особом шрифте."""
        if not any("\ue000" <= sign <= "\uf8ff" for sign in text):
            return text
        return "".join(
            self._known(symbol(ord(sign), font)) if "\ue000" <= sign <= "\uf8ff" else sign
            for sign in text
        )

    def _symbol(self, node: Element) -> str:
        try:
            code = int(node.get("w:char", ""), 16)
        except ValueError:
            return ""
        return self._known(symbol(code, node.get("w:font", "")))

    def _known(self, sign: str | None) -> str:
        if sign is None:
            self._gaps.add(GapKind.SYMBOL)
        return sign or NO_SYMBOL

    def _form_field(self, node: Element) -> Iterator[TextRun]:
        """Поле старой формы: галочка — знаком; у списка выбранное в тексте не записано."""
        box = child(node, "w:ffData", "w:checkBox")
        if box is not None:
            state = is_on(box.find("w:checked"))
            checked = is_on(box.find("w:default")) if state is None else state
            yield TextRun(text="☒" if checked else "☐")
        elif child(node, "w:ffData", "w:ddList") is not None:
            self._gaps.add(GapKind.FORM)

    # --- Рисунки ----------------------------------------------------------------

    def _drawing(self, node: Element, line: _Line, width: int) -> Iterator[TextRun]:
        """Картинки и надписи рисунка; остальное — в список того, что не показано."""
        for item in node:
            tag = item.tag
            if tag == "wp:extent":
                width = number(item.get("cx")) // _EMU_PER_PX
            elif tag == "mc:AlternateContent":
                if (branch := alternative(item)) is not None:
                    yield from self._drawing(branch, line, width)
            elif tag == "pic:pic":
                blip = next(item.iter("a:blip"), None)
                yield self._picture(blip.get("r:embed", "") if blip is not None else "", width)
            elif tag == "v:imagedata":
                yield self._picture(item.get("r:id", ""), 0)
            elif tag in {"c:chart", "cx:chart"}:
                self._gaps.add(GapKind.CHART)
            elif tag == "dgm:relIds":
                self._gaps.add(GapKind.DIAGRAM)
            elif tag == "o:OLEObject":
                self._gaps.add(GapKind.OBJECT)
            elif tag == "w:txbxContent":
                if blocks := self._blocks(item):
                    self._text_box(line, blocks)
            elif tag == "v:textpath" and item.get("string", "").strip():  # подложка «Образец»
                text = TextRun(text=item.get("string", ""))
                self._budget.take(2, len(text.text))
                self._text_box(line, [Paragraph(type="p", runs=[text])])
            else:
                if tag == "wps:wsp" or tag in _VML_SHAPES:
                    self._count_shape(item)
                yield from self._drawing(item, line, width)

    def _text_box(self, line: _Line, blocks: list[Block]) -> None:
        self._gaps.add(GapKind.TEXT_BOX)
        self._budget.take(1)
        line.after.append(Frame(type="frame", title=TEXT_BOX, blocks=blocks))

    def _count_shape(self, shape: Element) -> None:
        """Фигура, от которой в просмотре ничего не останется: ни текста, ни картинки."""
        speaking = {"w:txbxContent", "v:imagedata", "v:textpath"}
        if not any(item.tag in speaking for item in shape.iter()):
            self._gaps.add(GapKind.SHAPE)

    def _picture(self, link_id: str, width: int) -> TextRun:
        link = self._parts.links(self._part).get(link_id)
        name = link.target if link else ""
        if name not in self._pictures:
            self._pictures[name] = self._store_image(name)
        place = self._pictures[name]
        if place is None:
            self._gaps.add(GapKind.PICTURE)
            return TextRun(text=NO_PICTURE, note=True)
        return TextRun(image=place, width=max(width, 0))

    def _store_image(self, name: str) -> int | None:
        """Картинка заново собранной WebP; формат не показать (WMF, EMF) — None."""
        try:
            data = self._parts.read(name, _IMAGE_SOURCE_MAX_BYTES)
            if data is None:
                return None
            image = reencode_image(data, _IMAGE_SIDE_PX, method=2)
        except FileRejectedError:
            return None
        self._images.append(image)
        if len(self._images) > MAX_IMAGES or sum(map(len, self._images)) > IMAGES_MAX_BYTES:
            raise TooBigError("too many pictures")
        return len(self._images) - 1


def _is_properties(tag: str) -> bool:
    return tag in _SILENT or (tag.startswith("w:") and tag.endswith(("Pr", "PrEx", "PrChange")))


def _nested(node: Element, tag: str) -> Iterator[Element]:
    """Строки таблицы и ячейки строки — в том числе внутри элементов управления и правок."""
    for item in node:
        if item.tag == tag:
            yield item
        elif not _is_properties(item.tag):
            yield from _nested(item, tag)


def _note_mark(kind: str, place: int) -> str:
    return str(place) if kind == "footnotes" else to_roman(place)


def _append(line: _Line, run: TextRun, flags: dict[str, bool], change: _Change) -> None:
    """Дописать кусок; Word режет строку на куски одного вида — такие склеиваются."""
    run.bold = flags.get("w:b", False)
    run.italic = flags.get("w:i", False)
    run.strike = flags.get("w:strike", False) or flags.get("w:dstrike", False)
    run.change = change
    if run.image is None and not run.text:
        return
    last = line.runs[-1] if line.runs else None
    if last is not None and last.model_copy(update={"text": run.text}) == run and run.text:
        last.text += run.text
    else:
        line.runs.append(run)
