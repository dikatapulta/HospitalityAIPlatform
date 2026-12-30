"""Кнопки печати кабинета помечены `data-prints` (#1927): в приложении iPhone со значка «Домой»
`static/print_hint.js` прячет именно их и ставит подсказку открыть страницу в Safari. Новая кнопка
печати без пометки молча не работала бы на iPhone — тест называет её. Сама подсказка — браузерный
тест `tests/browser/test_print_hint.py`."""

from __future__ import annotations

import re
from pathlib import Path

PORTAL = Path(__file__).resolve().parents[1]
# Кнопки, по которым скрипт страницы зовёт window.print.
PRINT_CONTROLS = (
    "data-memo-print",
    "data-print-files",
    "data-print-memo-only",
    "data-print-slips",
    'id="report-print"',
    "data-sheet-print",
    'id="kx-print"',
    'id="tr-print"',
    'data-action="print"',
    "data-handover-print",
)
# Ссылка «Печать» листа передачи смены сама открывает окно печати (handover_print.js); такая же
# ссылка на странице передачи ведёт на этот лист и печатью не является.
PRINT_LINKS = {"handover_print.html": 'href="{{ print_href }}"'}


def _tags(text: str) -> list[str]:
    return re.findall(r"<(?:button|a)\b[^>]*>", text)


def test_every_print_control_is_marked() -> None:
    found = []
    for path in sorted((PORTAL / "templates").glob("*.html")):
        text = path.read_text(encoding="utf-8")
        if '{% extends "_operator_layout.html" %}' in text:
            continue  # консоль оператора — не кабинет, со значка «Домой» её не открывают
        for tag in _tags(text):
            link = PRINT_LINKS.get(path.name)
            if any(control in tag for control in PRINT_CONTROLS) or (link and link in tag):
                found.append(path.name)
                assert "data-prints" in tag, f"{path.name}: {tag}"
    assert len(found) == 13, found


def test_every_script_that_prints_is_known() -> None:
    """Скрипт, зовущий window.print, — из известных: новый — сюда, его кнопку — в PRINT_CONTROLS."""
    printing = {
        path.name
        for path in (PORTAL / "static").glob("*.js")
        if "window.print()" in path.read_text(encoding="utf-8")
    }
    assert printing == {
        "arrival_slips.js",
        "checkin.js",
        "demo_handover.js",
        "file_viewer.js",  # своя «Печать» в окне файла прячется там же, в приложении iPhone
        "handover_print.js",
        "memo_print_files.js",
        "memos.js",
        "mentor_codex.js",
        "mentor_translation.js",
        "report.js",
        "team_batch.js",
    }


def test_layout_carries_the_hint() -> None:
    layout = (PORTAL / "templates" / "layout.html").read_text(encoding="utf-8")
    assert '{% include "_print_hint.html" %}' in layout
