"""Текст статьи кодекса: пункты, подпункты и абзацы (spec 0048 §3) — и казахский блок статьи
(spec 0116 §3).

Одна разметка на два языка: русский текст статьи и блок «##### Қазақша. Название» сразу после
её «Источник:» разбираются одной функцией `add_text_line`, а «как текст стоит в кодексе» —
одной `render_body`. Строку источника каждый язык узнаёт сам: «Источник:» и «Дереккөз:».
Отпечаток пары и сверки отметки «Перевод проверен» — `translations.py`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

_POINT = re.compile(r"^(\d+)\.\s+(.+)$")
_SUBPOINT = re.compile(r"^(\d+)\)\s+(.+)$")
# Казахский блок статьи (spec 0116 §3): заголовок пятого уровня и источник по-казахски.
KK_HEADING = re.compile(r"^#####\s+Қазақша\.\s+(.+)$", re.IGNORECASE)
KK_SOURCE = re.compile(r"^Дереккөз:\s*(.+)$", re.IGNORECASE)


@dataclass
class CodexPoint:
    number: str  # "" — абзац без номера
    text: str
    subpoints: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class CodexTranslation:
    """Казахский текст статьи: название, пункты и «Дереккөз:» — источник по-казахски."""

    title: str
    line: int  # строка заголовка блока — для ошибки разметки
    points: list[CodexPoint] = field(default_factory=list)
    source: str = ""

    @property
    def body(self) -> str:
        return render_body(self.points)

    def problem(self, max_chars: int) -> str:
        """Что не так с законченным блоком — для ошибки разметки; всё верно — ""."""
        if not self.points:
            return "без текста"
        if not self.source:
            return "без строки «Дереккөз: …»"
        return f"длиннее {max_chars} знаков" if len(self.body) > max_chars else ""


def render_body(points: Sequence[CodexPoint]) -> str:
    """Текст без заголовка и источника — как он стоит в кодексе."""
    lines: list[str] = []
    for point in points:
        lines.append(f"{point.number}. {point.text}" if point.number else point.text)
        lines.extend(f"{number}) {text}" for number, text in point.subpoints)
    return "\n".join(lines)


def add_text_line(points: list[CodexPoint], line: str) -> str | None:
    """Добавить строку пункта, подпункта или абзаца; ответ — что не так в разметке, или `None`."""
    if sub := _SUBPOINT.match(line):
        if not points or not points[-1].number:
            return "подпункт «1)» без пункта «1.» перед ним"
        subpoints = points[-1].subpoints
        if int(sub.group(1)) != len(subpoints) + 1:
            return f"подпункт {sub.group(1)}) вместо {len(subpoints) + 1})"
        subpoints.append((sub.group(1), sub.group(2).strip()))
        return None
    if point := _POINT.match(line):
        expected = sum(1 for p in points if p.number) + 1
        if int(point.group(1)) != expected:
            return f"пункт {point.group(1)}. вместо {expected}."
        points.append(CodexPoint(point.group(1), point.group(2).strip()))
        return None
    points.append(CodexPoint("", line))
    return None


def point_shape(body: str) -> list[int]:
    """Устройство текста: у каждого пункта «1.» — число его подпунктов «1)»; абзацы не в счёт.

    По тексту, а не по дереву разбора: сверка отметки читает строку индекса статей.
    """
    shape: list[int] = []
    for line in body.splitlines():
        if _POINT.match(line):
            shape.append(0)
        elif _SUBPOINT.match(line) and shape:
            shape[-1] += 1
    return shape


def paragraph_count(body: str) -> int:
    """Абзацев без номера — тех, что `point_shape` не считает."""
    return sum(1 for line in body.splitlines() if not (_POINT.match(line) or _SUBPOINT.match(line)))
