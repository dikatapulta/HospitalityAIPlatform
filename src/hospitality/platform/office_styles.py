"""Стили и списки Word для просмотра (spec 0077 §5.2, #1911): чем выделен текст и какой у пункта
номер. Номеров в тексте файла нет — Word считает их сам по `numbering.xml`, а на «п. 3.2» ссылаются,
поэтому счёт здесь тот же: уровни, свой старт, номера через стиль абзаца.

Как и `office_word.py`, исполняется только в дочернем процессе песочницы.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final
from xml.etree.ElementTree import Element

from hospitality.platform.office_parts import is_on, number

_LEVELS: Final = 9
_CHAIN_LIMIT: Final = 20  # стиль на основе стиля; кольцо в битом файле не зациклит
_BULLET: Final = "•"
# Знаки из шрифтов Symbol и Wingdings: в файле — код места в шрифте, без него — пустой квадрат.
_SYMBOL_FONT: Final = {
    0xA3: "≤", 0xAE: "→", 0xB0: "°", 0xB1: "±", 0xB3: "≥", 0xB4: "×", 0xB7: "•", 0xB9: "≠",
}  # fmt: skip
_WINGDINGS: Final = {
    0x6C: "●", 0x6E: "■", 0x6F: "☐", 0x71: "☐", 0x76: "❖", 0x9F: "•", 0xA7: "▪", 0xA8: "☐",
    0xD8: "➢", 0xE0: "→", 0xFB: "✗", 0xFC: "✓", 0xFD: "☒", 0xFE: "☑",
}  # fmt: skip
_RUSSIAN: Final = "абвгдежзиклмнопрстуфхцчшщыэюя"  # без ё, й, ъ и ь — как нумерует Word
_ROMAN: Final = (
    (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
    (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
)  # fmt: skip
_PLACE: Final = re.compile(r"%([1-9])")
FLAGS: Final = ("w:b", "w:i", "w:strike", "w:dstrike", "w:vanish")


def child(node: Element | None, *path: str) -> Element | None:
    """Потомок по цепочке имён. Не `find("a/b")`: тот счёл бы `w:` префиксом из своей карты."""
    for name in path:
        if node is None:
            return None
        node = node.find(name)
    return node


def value(node: Element | None, *path: str) -> str:
    """Атрибут `w:val` потомка; нет его — пустая строка."""
    found = child(node, *path)
    return found.get("w:val", "") if found is not None else ""


def symbol(code: int, font: str) -> str | None:
    """Знак из шрифта Symbol или Wingdings; здесь такого нет — None."""
    return (_WINGDINGS if "wingdings" in font.lower() else _SYMBOL_FONT).get(code & 0xFF)


class Styles:
    """`styles.xml`: свойства, которые абзац и кусок текста берут от своего стиля."""

    def __init__(self, root: Element | None) -> None:
        nodes = root.findall("w:style") if root is not None else []
        self._styles = {node.get("w:styleId", ""): node for node in nodes}
        self._default = next(
            (
                node.get("w:styleId", "")
                for node in nodes
                if node.get("w:type") == "paragraph" and node.get("w:default") in {"1", "true"}
            ),
            "",
        )
        self._run_defaults = child(root, "w:docDefaults", "w:rPrDefault", "w:rPr")
        self._flags: dict[str, dict[str, bool]] = {}

    def paragraph_style(self, properties: Element | None) -> str:
        return value(properties, "w:pStyle") or self._default

    def _chain(self, style: str) -> list[Element]:
        chain: list[Element] = []
        while (node := self._styles.get(style)) is not None and len(chain) < _CHAIN_LIMIT:
            chain.append(node)
            style = value(node, "w:basedOn")
        return chain

    def _style_flags(self, style: str) -> dict[str, bool]:
        """Выделения стиля с учётом тех, на которых он основан: ближний главнее."""
        if style not in self._flags:
            flags: dict[str, bool] = {}
            for node in reversed(self._chain(style)):
                flags |= _direct_flags(child(node, "w:rPr"))
            self._flags[style] = flags
        return self._flags[style]

    def run_flags(self, properties: Element | None, paragraph_style: str) -> dict[str, bool]:
        """Выделения куска текста: свои, стиля знака, стиля абзаца, умолчания документа."""
        return (
            _direct_flags(self._run_defaults)
            | self._style_flags(paragraph_style)
            | self._style_flags(value(properties, "w:rStyle"))
            | _direct_flags(properties)
        )

    def heading(self, properties: Element | None, style: str) -> int:
        """Уровень заголовка 1–6; обычный текст — 0."""
        chain = self._chain(style)
        levels = [value(properties, "w:outlineLvl")]
        levels += [value(node, "w:pPr", "w:outlineLvl") for node in chain]
        outline = number(next((level for level in levels if level), ""), 9)
        if outline < _LEVELS:
            return min(outline + 1, 6)
        named = any(value(node, "w:name").lower() == "title" for node in chain)
        return 1 if named else 0

    def list_place(self, properties: Element | None, style: str) -> tuple[str, int | None]:
        """Список абзаца и уровень в нём; уровень None — его скажет описание списка."""
        list_id = level = ""
        for node in [properties, *(child(node, "w:pPr") for node in self._chain(style))]:
            place = child(node, "w:numPr")
            level = level or ("" if list_id else value(place, "w:ilvl"))
            list_id = list_id or value(place, "w:numId")
        return list_id, number(level) if level else None

    def style_list(self, style: str) -> str:
        return value(self._styles.get(style), "w:pPr", "w:numPr", "w:numId")

    def chain_names(self, style: str) -> list[str]:
        return [node.get("w:styleId", "") for node in self._chain(style)]


def _direct_flags(properties: Element | None) -> dict[str, bool]:
    if properties is None:
        return {}
    found = {name: is_on(properties.find(name)) for name in FLAGS}
    return {name: flag for name, flag in found.items() if flag is not None}


@dataclass(slots=True)
class _Level:
    form: str
    text: str
    start: int
    style: str  # стиль абзаца, который сам ставит этот уровень
    legal: bool  # «юридическая» нумерация: старшие номера — арабскими
    restart: int | None  # после какого уровня счёт заново; None — после любого старшего


@dataclass(slots=True)
class _List:
    counters: str  # чей счёт: списки с одним описанием продолжают друг друга
    levels: dict[int, _Level]
    restarts: dict[int, int] = field(default_factory=dict)


class Lists:
    """`numbering.xml`: номер или знак каждого следующего пункта."""

    def __init__(self, root: Element | None, styles: Styles) -> None:
        self._styles = styles
        self._counters: dict[str, dict[int, int]] = {}
        self._lists: dict[str, _List] = {}
        if root is None:
            return
        shapes = {node.get("w:abstractNumId", ""): node for node in root.findall("w:abstractNum")}
        nums = {node.get("w:numId", ""): node for node in root.findall("w:num")}
        for list_id, node in nums.items():
            shape_id = value(node, "w:abstractNumId")
            shape = shapes.get(shape_id)
            if linked := value(shape, "w:numStyleLink"):  # описание лежит у стиля списка
                shape_id = value(nums.get(styles.style_list(linked)), "w:abstractNumId")
                shape = shapes.get(shape_id)
            entry = _List(shape_id, _levels(shape))
            for override in node.findall("w:lvlOverride"):
                level = number(override.get("w:ilvl"))
                entry.levels |= _levels(override)
                if start := value(override, "w:startOverride"):
                    entry.restarts[level] = number(start)
            self._lists[list_id] = entry

    def marker(self, properties: Element | None, style: str) -> tuple[str, int]:
        """Номер или знак пункта и его уровень с 1; не пункт списка — («», 0)."""
        list_id, level = self._styles.list_place(properties, style)
        entry = self._lists.get(list_id)
        if entry is None:
            return "", 0
        if level is None:
            by_style = {item.style: at for at, item in entry.levels.items() if item.style}
            names = self._styles.chain_names(style)
            level = next((by_style[name] for name in names if name in by_style), 0)
        shape = entry.levels.get(level)
        if shape is None:
            return "", 0
        counters = self._counters.setdefault(entry.counters, {})
        if (start := entry.restarts.pop(level, None)) is not None:
            counters[level] = start
        else:
            counters[level] = counters.get(level, shape.start - 1) + 1
        for deeper in [at for at in counters if at > level]:
            after = entry.levels[deeper].restart if deeper in entry.levels else None
            if after is None or level < after:
                del counters[deeper]
        return self._text(entry, shape, counters), level + 1

    def _text(self, entry: _List, shape: _Level, counters: dict[int, int]) -> str:
        if shape.form == "bullet":
            return shape.text

        def place(match: re.Match[str]) -> str:
            level = int(match[1]) - 1
            source = entry.levels.get(level)
            if source is None:
                return ""
            form = "decimal" if shape.legal and source.form != "decimalZero" else source.form
            return _count(counters.get(level, source.start), form)

        return _PLACE.sub(place, shape.text).strip()


def _levels(node: Element | None) -> dict[int, _Level]:
    levels: dict[int, _Level] = {}
    for item in node.findall("w:lvl") if node is not None else []:
        form = value(item, "w:numFmt") or "decimal"
        restart = value(item, "w:lvlRestart")
        levels[number(item.get("w:ilvl"))] = _Level(
            form=form,
            text=_bullet(item) if form == "bullet" else value(item, "w:lvlText"),
            start=number(value(item, "w:start"), 1),
            style=value(item, "w:pStyle"),
            legal=bool(is_on(item.find("w:isLgl"))),
            restart=number(restart) if restart else None,
        )
    return levels


def _bullet(level: Element) -> str:
    text = value(level, "w:lvlText").strip()
    fonts = child(level, "w:rPr", "w:rFonts")
    font = fonts.get("w:ascii", "") if fonts is not None else ""
    return "".join(
        symbol(ord(sign), font) or _BULLET if "\ue000" <= sign <= "\uf8ff" else sign
        for sign in text
    )


def _count(at: int, form: str) -> str:
    if form == "none":
        return ""
    if form == "decimalZero":
        return f"{at:02d}"
    if form in {"lowerRoman", "upperRoman"} and 0 < at < 4000:
        roman = to_roman(at)
        return roman.upper() if form == "upperRoman" else roman
    letters = {
        "lowerLetter": "abcdefghijklmnopqrstuvwxyz",
        "upperLetter": "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "russianLower": _RUSSIAN,
        "russianUpper": _RUSSIAN.upper(),
    }.get(form)
    if letters and at > 0:
        times, place = divmod(at - 1, len(letters))
        return letters[place] * (times + 1)  # после «z» идёт «aa», затем «bb»
    return str(at)


def to_roman(at: int) -> str:
    out = ""
    for size, sign in _ROMAN:
        times, at = divmod(at, size)
        out += sign * times
    return out
