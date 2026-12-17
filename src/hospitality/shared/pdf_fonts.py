"""Общий шрифт PDF-бумаг: черновик АВР (spec 0086 Р-7) и коммерческое предложение (spec 0106 §5).

Noto Sans (`fonts/`, лицензия OFL — `fonts/NotoSans-OFL.txt`): кириллица, казахские буквы, «₸»
и «№». Один шрифт на все бумаги — файл лежит в `shared`, потому что его берут и адаптер 1С, и
доменный модуль, а модуль адаптеры не импортирует (FOUNDATION §5.1).
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from fpdf import FPDF

FONT_DIR: Final = Path(__file__).with_name("fonts")
FONT_FAMILY: Final = "NotoSans"


def add_noto_sans(pdf: FPDF) -> None:
    """Подключить обычное и жирное начертание к документу."""
    pdf.add_font(FONT_FAMILY, "", FONT_DIR / "NotoSans-Regular.ttf")
    pdf.add_font(FONT_FAMILY, "B", FONT_DIR / "NotoSans-Bold.ttf")
