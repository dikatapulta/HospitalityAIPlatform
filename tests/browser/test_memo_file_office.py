"""Word и Excel в окне просмотра карточки (spec 0077 §5.2, #1911) против `live`: упрощённый вид
собирает скрипт страницы, поэтому таблицу, прокрутку и бумагу видит только браузер.

Файлы — `tests/office_files.py`, приёмы окна и бумаги — `test_memo_file_sheets.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests import office_files as office
from tests.browser.chrome import Chrome, Tab
from tests.browser.live import Live
from tests.browser.test_file_viewer import CLOSE, IPHONE_APP, VIEWER, _escape
from tests.browser.test_memo_file_sheets import (
    DOWNLOAD,
    MARKS,
    PRINT,
    STATUS,
    _assert_closed,
    _open_card,
    _show,
    _visible,
)
from tests.browser.test_memo_print_files import (
    File,
    _paper,
    _text,
    desk,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png

pytestmark = pytest.mark.browser

PAGES = 'document.querySelector("[data-viewer-pages]")'
_MARKUP = (
    "&lt;img src=x onerror=window.__hacked=1&gt;&lt;script&gt;window.__hacked=1&lt;/script&gt;"
)
_LONG = "".join(office.paragraph(f"Пункт {at}. " + "Условия поставки. " * 12) for at in range(60))
LETTER: File = ("Письмо.docx", office.letter(office.paragraph(_MARKUP) + _LONG))
ESTIMATE: File = ("Смета.xlsx", office.estimate())
WIDE: File = (
    "Табель.xlsx",
    office.xlsx(
        {
            "Март": office.rows(
                *(
                    office.text(f"A{row}", f"Сотрудник {row}")
                    + "".join(office.value(f"{letter}{row}", 8) for letter in "BCDEFGHIJKLMNOPQ")
                    for row in range(1, 41)
                )
            ),
            "Итог": office.rows(office.text("A1", _MARKUP)),
        }
    ),
)

PRICES: File = (
    "Цены.xlsx",
    office.sheet_pictures(
        office.anchor(1, 1, "b.png", 200) + office.anchor(0, 1, "a.png"),
        {"a.png": make_png((90, 60)), "b.png": make_png((300, 100))},
    ),
)


def _all(tab: Tab, selector: str) -> list[str]:
    found: list[str] = tab.eval(
        f"[...{PAGES}.querySelectorAll({json.dumps(selector)})].map((node) => node.textContent)"
    )
    return found


def _box(tab: Tab, selector: str) -> dict[str, float]:
    box: dict[str, Any] = tab.eval(
        f"(() => {{ const b = {PAGES}.querySelector({json.dumps(selector)})"
        ".getBoundingClientRect(); return {left: b.left, top: b.top, right: b.right}; })()"
    )
    return box


def test_word_opens_as_text_and_prints_with_the_mark_on_every_page(tab: Tab, desk: Live) -> None:
    """Абзацы, таблица и картинка — в окне; разметка из файла — буквами. На бумаге тот же вид,
    пометка и номер записки — на каждой странице, карточки нет."""
    _, number = _open_card(tab, desk, LETTER)
    _show(tab, sheets=1)
    mark = f"Приложение 1 к записке {number}"
    assert tab.eval(MARKS) == [mark]
    assert _all(tab, ".office-hint") == ["Упрощённый вид. Точный — в самом файле: «Скачать»."]
    assert "Не показано: примечания (1); скрытый текст; диаграммы (1)." in _all(
        tab, ".office-notice p"
    )
    assert _all(tab, '[role="heading"]') == ["1. Предложение", "1.1. Состав", "1.2. Цены"]
    assert _all(tab, "ins") == ["30"] and _all(tab, "del") == ["5"]
    assert _all(tab, "td")[:3] == ["Позиция", "Условия", "Стол"]
    tab.wait(f"{PAGES}.querySelector('.office-picture').naturalWidth === 240")
    assert any("<script>" in line for line in _all(tab, "p"))
    assert tab.eval(f"{PAGES}.querySelectorAll('script, a, iframe').length") == 0
    assert tab.eval("window.__hacked === undefined")
    assert tab.eval(f"{PAGES}.scrollWidth <= {PAGES}.clientWidth")

    tab.tap(PRINT)
    assert tab.eval("window.__prints") == 1
    paper = _paper(tab)
    assert len(paper) > 2
    for place, page in enumerate(paper, start=1):
        text = _text(page)
        assert f"{mark} · упрощённый вид" in text and text.count("Приложение 1") == 1
        assert f"Служебная записка № {number}" in text
        assert f"Стр. {place} из {len(paper)}" in text
        assert "Закупка мебели для лобби" not in text
    printed = " ".join(_text(page) for page in paper)
    assert "Упрощённый вид. Точный" in printed and "Пункт 0." in printed and "Пункт 59." in printed
    tab.tap(CLOSE)
    _assert_closed(tab)


def test_each_word_file_prints_with_its_own_mark(tab: Tab, desk: Live) -> None:
    """Собранный лист страница помнит: после второго файла у первого — снова своя пометка."""
    note: File = ("Записка.docx", office.docx(office.paragraph("Коротко")))
    _, number = _open_card(tab, desk, note, LETTER)
    for place in (1, 2, 1):
        _show(tab, place, sheets=1)
        for page in _paper(tab):
            assert f"Приложение {place} к записке {number} · упрощённый вид" in _text(page)
        tab.tap(CLOSE)
        _assert_closed(tab)


def test_word_is_not_printed_where_pages_cannot_carry_the_mark(tab: Tab, desk: Live) -> None:
    """Safari и Firefox (класса memo-paged нет): кнопки «Печать» нет, клавиши печатают причину."""
    _open_card(tab, desk, LETTER)
    tab.eval('document.documentElement.classList.remove("memo-paged"); 1')
    _show(tab, sheets=1)
    assert not _visible(tab, PRINT) and _visible(tab, DOWNLOAD)
    [page] = _paper(tab)
    assert "напечатайте из Word" in _text(page) and "Пункт" not in _text(page)


def test_excel_shows_sheets_with_values_and_does_not_print(tab: Tab, desk: Live) -> None:
    _, number = _open_card(tab, desk, ESTIMATE)
    _show(tab, sheets=1)
    assert tab.eval(MARKS) == [f"Приложение 1 к записке {number}"]
    assert _all(tab, ".office-sheet-name") == ["Смета", "Цены"]
    cells = [text.replace("\u00a0", " ") for text in _all(tab, "td")]
    for shown in ("31.12.2026", "1 250 000,50 ₸", "62,5%", "не посчитано", "8 500,00 ₸"):
        assert shown in cells
    assert "Резерв" not in cells
    assert "Скрытые листы не показаны: «Расчёт»." in _all(tab, ".office-notice p")
    assert not _visible(tab, PRINT) and _visible(tab, DOWNLOAD)
    [page] = _paper(tab)
    assert "напечатайте из Excel" in _text(page) and "Покраска" not in _text(page)


def test_excel_keeps_the_struck_price_and_shows_sheet_pictures(tab: Tab, desk: Live) -> None:
    """Старая цена зачёркнута, новая — нет; фото товара — под таблицей, у каждого его ячейка, и
    на телефоне шире окна не выходят (#1926)."""
    _open_card(tab, desk, PRICES)
    _show(tab, sheets=1)
    assert _all(tab, "td s") == ["100 000"]
    assert "100 000 120 000" in _all(tab, "td")
    assert _all(tab, ".office-sheet-picture figcaption") == ["У ячейки B1", "У ячейки B2"]
    tab.wait(
        f"[...{PAGES}.querySelectorAll('.office-sheet-picture img')]"
        ".map((image) => image.naturalWidth).join() === '90,300'"
    )
    assert _box(tab, ".office-sheet-picture:last-child img")["right"] <= Tab.WIDTH
    assert any("стоят под таблицей" in line for line in _all(tab, ".office-notice p"))
    assert tab.eval("document.documentElement.scrollWidth <= window.innerWidth")


def test_wide_table_scrolls_inside_the_window(tab: Tab, desk: Live) -> None:
    """Телефон: таблица едет вбок в окне, номера строк и буквы столбцов — у края, слова сверху
    на месте; страница под окном не сдвигается. Кнопка листа прокручивает к нему."""
    _open_card(tab, desk, WIDE)
    _show(tab, sheets=1)
    assert tab.eval(f"{PAGES}.scrollWidth > {PAGES}.clientWidth + 200")
    before = _box(tab, ".office-hint")
    tab.eval(f"{PAGES}.scrollLeft = 300; {PAGES}.scrollTop = 500; 1")
    assert _box(tab, "tbody th")["left"] == pytest.approx(0, abs=1)
    assert _box(tab, "thead th:nth-child(5)")["top"] == pytest.approx(
        tab.eval(f"{PAGES}.getBoundingClientRect().top"), abs=1
    )
    hint = _box(tab, ".office-hint")
    assert hint["left"] == pytest.approx(before["left"], abs=5) and hint["right"] <= Tab.WIDTH
    assert tab.eval("window.scrollX") == 0
    assert tab.eval("document.documentElement.scrollWidth <= window.innerWidth")

    tab.eval(f"{PAGES}.scrollTop = 0; {PAGES}.scrollLeft = 0; 1")
    tab.tap(".office-tab:last-child")
    tab.wait(f"{PAGES}.scrollTop > 200")
    assert tab.eval("window.__hacked === undefined")
    _escape(tab)
    _assert_closed(tab)


def test_closing_stops_the_reading(tab: Tab, desk: Live) -> None:
    _open_card(tab, desk, ESTIMATE)
    tab.eval(
        "window.fetch = (url, {signal}) => new Promise((_, no) =>"
        ' signal.addEventListener("abort", () => { window.__aborted = true; no(signal.reason); }));'
        "1"
    )
    tab.tap("[data-sheets-href]")
    tab.wait(f'{STATUS} === "Готовим страницы…"')
    tab.eval("history.back()")
    tab.wait(f"window.__aborted && !{VIEWER}.open && history.state === null")


def test_download_saves_the_stored_file(
    chrome: Chrome, tab: Tab, desk: Live, tmp_path: Path
) -> None:
    _open_card(tab, desk, LETTER)
    chrome.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(tmp_path)})
    try:
        _show(tab, sheets=1)
        tab.tap(DOWNLOAD)
        saved = tmp_path / LETTER[0]
        for _ in range(100):
            if saved.exists():
                break
            tab.sleep(0.1)
        assert saved.read_bytes() == LETTER[1]
        assert tab.eval(f"{VIEWER}.open")
    finally:
        chrome.send("Browser.setDownloadBehavior", {"behavior": "default"})


def test_iphone_app_reads_and_shares(tab: Tab, desk: Live) -> None:
    """Приложение iPhone: содержимое читается, «Печати» нет, «Скачать» — меню телефона, после него
    снова содержимое."""
    tab.init_script(IPHONE_APP)
    _open_card(tab, desk, LETTER, ESTIMATE)
    for place, name in ((1, LETTER[0]), (2, ESTIMATE[0])):
        _show(tab, place, sheets=1)
        assert not _visible(tab, PRINT)
        tab.tap(DOWNLOAD)
        tab.tap("[data-viewer-share]")
        assert tab.wait(f"window.__shared[{place - 1}]")[0] == name
        tab.wait('document.querySelector("[data-viewer-ready]").hidden')
        assert _visible(tab, "[data-viewer-pages]") and _all(tab, ".office-hint")
        tab.tap(CLOSE)
        _assert_closed(tab)
