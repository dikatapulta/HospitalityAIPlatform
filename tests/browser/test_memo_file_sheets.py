"""Файл записки листами в окне просмотра (spec 0077 §5.2, #1907) против `live`: пометка над каждым
листом, «Печать» и «Скачать» рядом с крестиком, на бумаге — только этот файл.

Бумага — «Сохранить как PDF» самого Chrome при открытом окне. Приложение iPhone тест подменяет,
как `test_file_viewer.py`: живой телефон он не доказывает.
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import re
import uuid
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PageObject

from tests.browser.chrome import Chrome, Tab
from tests.browser.live import Live
from tests.browser.test_file_viewer import CLOSE, IPHONE_APP, VIEWER, _close_box, _escape, _touch
from tests.browser.test_memo_print_files import (
    INVOICE,
    LETTER,
    PHOTO,
    WITH_FILES,
    File,
    _landscape,
    _paper,
    _press,
    _printed,
    _sent_memo,
    _text,
    desk,  # noqa: F401  (фикстура для pytest)
)
from tests.browser.test_staff_paths import staff_login
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_pages import make_pdf

pytestmark = pytest.mark.browser

PRINT = "[data-viewer-print]"
DOWNLOAD = "[data-viewer-download]"
STATUS = 'document.querySelector("[data-viewer-status]").textContent'
MARKS = (
    '[...document.querySelectorAll("[data-viewer-pages] .memo-file-mark")]'
    ".map((mark) => mark.textContent)"
)
LOCKED: File = ("Договор.pdf", make_pdf(password="1234"))
WIDE: File = ("Смета.pdf", make_pdf(1, landscape=(1,)))
# Окно печати остановило бы тест, запросы листов — считаются. Звука у страницы нет: плашка «Звук
# выключен» уходит с первым же касанием, и карточка сдвигалась бы прямо под пальцем.
WATCH = """
  window.AudioContext = window.webkitAudioContext = undefined;
  window.__prints = 0; window.print = () => { window.__prints += 1; };
  window.__sheets = 0; const real = window.fetch;
  window.fetch = (url, options) => {
    if (String(url).includes("/sheets")) window.__sheets += 1;
    return real(url, options);
  };
"""


def _visible(tab: Tab, selector: str) -> bool:
    seen: bool = tab.eval(
        f"Boolean(document.querySelector({json.dumps(selector)})?.getClientRects().length)"
    )
    return seen


def _open_card(tab: Tab, live: Live, *files: File) -> tuple[uuid.UUID, str]:
    """Карточка отправленной записки с файлами: id и номер."""
    memo_id = live.check(lambda: _sent_memo(live, files))
    tab.init_script(WATCH)
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/memos/{memo_id}")
    # Плашки кабинета встают по первому ответу сигнала, уже после загрузки, и сдвигают карточку:
    # место прокрутки до них с местом после закрытия окна не сравнить.
    tab.wait(
        'performance.getEntriesByType("resource").some('
        '(entry) => entry.name.endsWith("/api/requests/signal") && entry.responseEnd > 0)'
    )
    tab.eval("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
    running = tab.eval('document.querySelector(".memo-paper-running").textContent')
    return memo_id, running.split("№ ")[1].strip()


def _show(tab: Tab, place: int = 1, *, sheets: int) -> None:
    """Нажать на файл номер `place` и дождаться листов."""
    link = f".memo-file-list li:nth-child({place}) [data-file-link]"
    tab.eval(f"document.querySelector({json.dumps(link)}).scrollIntoView({{block: 'center'}})")
    tab.eval("window.__scroll = window.scrollY; 1")
    tab.tap(link)
    tab.wait(f"{VIEWER}.open && ({MARKS}).length === {sheets}", timeout=30)
    assert _visible(tab, "[data-viewer-pages]")


def _assert_closed(tab: Tab) -> None:
    tab.wait(f"!{VIEWER}.open && history.state === null")
    tab.wait("window.scrollY === window.__scroll")
    # Уборка — в событии close: оно приходит чуть позже, чем окно перестаёт быть открытым.
    tab.wait('!document.documentElement.classList.contains("memo-file-only")')


def _look(page: PageObject) -> tuple[str, tuple[float, ...], list[tuple[int, int]]]:
    """Лист без счётчика «Стр. N из M» — он у каждой пачки свой: слова, размер, картинка."""
    pictures = [Image.open(io.BytesIO(image.data or b"")).size for image in page.images]
    return re.sub(r"Стр\. \d+ из \d+", "", _text(page)), tuple(page.mediabox), pictures


def test_pdf_opens_as_marked_pages_and_prints_alone(tab: Tab, desk: Live) -> None:
    """PDF с карточки: все страницы с пометкой и прокруткой; на бумаге — ровно те листы, что даёт
    для этого файла «Печать с приложениями», без карточки; окно после печати открыто."""
    memo_id, number = _open_card(tab, desk, INVOICE, PHOTO)
    _show(tab, sheets=3)
    marks = [f"Приложение 1 к записке {number} · лист {page} из 3" for page in (1, 2, 3)]
    assert tab.eval(MARKS) == marks
    assert tab.eval(
        '(() => { const p = document.querySelector("[data-viewer-pages]");'
        " return p.scrollHeight > p.clientHeight && p.scrollWidth <= p.clientWidth; })()"
    )
    box = _close_box(tab)
    assert box["size"] >= 44 and box["right"] <= Tab.WIDTH

    tab.tap(PRINT)
    assert tab.eval("window.__prints") == 1 and tab.eval(f"{VIEWER}.open")
    invoice = _paper(tab)
    assert [_landscape(page) for page in invoice] == [False, True, False]
    for place, (page, mark) in enumerate(zip(invoice, marks, strict=True), start=1):
        text = _text(page)
        assert mark in text and f"Стр. {place} из 3" in text
        assert f"Служебная записка № {number}" in text
        assert "Закупка мебели" not in text and len(page.images) == 1
    # Safari и Firefox (класса memo-paged нет): альбомный лист — на книжной странице, номер
    # записки внизу каждой ставит строка, а не поле страницы.
    tab.eval('document.documentElement.classList.remove("memo-paged"); 1')
    plain = _paper(tab)
    assert [_landscape(page) for page in plain] == [False] * 3
    for page, mark in zip(plain, marks, strict=True):
        assert mark in _text(page) and f"Служебная записка № {number}" in _text(page)
        assert "Стр." not in _text(page) and len(page.images) == 1
    tab.eval('document.documentElement.classList.add("memo-paged"); 1')
    tab.tap(CLOSE)
    _assert_closed(tab)

    _show(tab, 2, sheets=1)
    photo = _paper(tab)
    assert f"Приложение 2 к записке {number} · лист 1 из 1" in _text(photo[0])
    tab.tap(CLOSE)
    _assert_closed(tab)
    assert "Закупка мебели для лобби" in _text(_paper(tab)[0])  # закрыли — печатается карточка

    tab.init_script("window.__prints = []; window.print = () => window.__prints.push(2);")
    tab.goto(f"{desk.base}/staff/{desk.slug}/memos/{memo_id}/print")
    _press(tab, WITH_FILES)
    _printed(tab, 1)
    together = _paper(tab)[1:]
    assert len(together) == 4
    for alone, packed in zip([*invoice, *photo], together, strict=True):
        assert _look(alone) == _look(packed)


def test_landscape_file_prints_without_an_empty_page(tab: Tab, desk: Live) -> None:
    """Первый же лист альбомный: пустой книжной страницы перед ним нет."""
    _open_card(tab, desk, WIDE)
    _show(tab, sheets=1)
    [page] = _paper(tab)
    assert _landscape(page) and len(page.images) == 1


def test_window_closes_every_way_and_draws_the_file_once(tab: Tab, desk: Live) -> None:
    """Крестик, нажатие мимо листов, «Назад», Esc; повторное нажатие листов не запрашивает."""
    _open_card(tab, desk, PHOTO)
    for close in (
        lambda: tab.tap(CLOSE),
        lambda: _touch(tab, Tab.WIDTH / 2, Tab.HEIGHT - 20),
        lambda: tab.eval("history.back()"),
        lambda: _escape(tab),
    ):
        _show(tab, sheets=1)
        close()
        _assert_closed(tab)
    assert tab.eval("window.__sheets") == 1


def test_closing_stops_the_preparation(tab: Tab, desk: Live) -> None:
    """Листы готовятся — это видно, «Печати» ещё нет; закрыли — загрузка прервана, следующее
    открытие загружает снова. Связи нет — причина в окне, «Скачать» остаётся."""
    _open_card(tab, desk, PHOTO)
    tab.eval(
        "window.__real = window.fetch; window.fetch = (url, {signal}) => new Promise((_, no) =>"
        ' signal.addEventListener("abort", () => { window.__aborted = true; no(signal.reason); }));'
        "1"
    )
    link = '[data-file-view="photo"]'
    tab.tap(link)
    tab.wait(f'{STATUS} === "Готовим страницы…"')
    assert not _visible(tab, PRINT) and _visible(tab, DOWNLOAD)
    tab.tap(CLOSE)
    tab.wait(f"window.__aborted && !{VIEWER}.open && history.state === null")
    assert tab.eval(STATUS) == ""

    tab.eval('window.fetch = async () => new Response("<html>", {status: 200}); 1')
    tab.tap(link)
    tab.wait(f'{STATUS}.startsWith("Файл не открылся")')
    assert not _visible(tab, PRINT) and _visible(tab, DOWNLOAD)
    tab.tap(CLOSE)
    tab.wait(f"!{VIEWER}.open && history.state === null")
    tab.eval("window.fetch = window.__real; 1")
    _show(tab, sheets=1)


def test_file_that_cannot_be_shown_says_why(tab: Tab, desk: Live) -> None:
    """PDF под паролем — причина своими словами и «Скачать»; Word — обычная ссылка, без окна."""
    _, number = _open_card(tab, desk, LOCKED, LETTER)
    _show(tab, sheets=1)
    assert tab.eval(MARKS) == [f"Приложение 1 к записке {number}"]
    note = tab.eval('document.querySelector("[data-viewer-pages] .memo-file-note").textContent')
    assert "закрыт паролем" in note and "за этим листом" not in note
    assert not _visible(tab, PRINT) and _visible(tab, DOWNLOAD)
    tab.tap(CLOSE)
    _assert_closed(tab)

    tab.eval(
        'window.addEventListener("click", (event) => {'
        " window.__ours = event.defaultPrevented; event.preventDefault(); }); 1"
    )
    tab.tap(".memo-file-list li:nth-child(2) [data-file-link]")
    tab.wait("window.__ours === false")
    assert not tab.eval(f"{VIEWER}.open")


def test_download_saves_the_stored_file(
    chrome: Chrome, tab: Tab, desk: Live, tmp_path: Path
) -> None:
    """«Скачать» сохраняет исходный файл под его именем: PDF — байт в байт, фото — файлом, а не
    новой вкладкой; окно остаётся открытым."""
    _open_card(tab, desk, INVOICE, PHOTO)
    chrome.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(tmp_path)})
    try:
        for place, sheets, name in ((1, 3, "Счёт на мебель.pdf"), (2, 1, "Поломка.webp")):
            _show(tab, place, sheets=sheets)
            tab.tap(DOWNLOAD)
            saved = tmp_path / name
            for _ in range(100):
                if saved.exists():
                    break
                tab.sleep(0.1)
            assert saved.exists(), [path.name for path in tmp_path.iterdir()]
            assert tab.eval(f"{VIEWER}.open")
            tab.tap(CLOSE)
            _assert_closed(tab)
    finally:
        chrome.send("Browser.setDownloadBehavior", {"behavior": "default"})
    assert (tmp_path / INVOICE[0]).read_bytes() == INVOICE[1]
    assert Image.open(tmp_path / "Поломка.webp").size == (900, 600)


def test_iphone_app_reads_and_shares_but_does_not_print(tab: Tab, desk: Live) -> None:
    """Приложение iPhone: листы читаются, «Печати» нет, «Скачать» — системное меню со своим именем
    у PDF и у фото, после меню — снова листы."""
    tab.init_script(IPHONE_APP)
    _open_card(tab, desk, INVOICE, PHOTO)
    for place, sheets, name, kind in (
        (1, 3, "Счёт на мебель.pdf", "application/pdf"),
        (2, 1, "Поломка.webp", "image/webp"),
    ):
        _show(tab, place, sheets=sheets)
        assert not _visible(tab, PRINT)
        tab.tap(DOWNLOAD)
        tab.tap("[data-viewer-share]")
        shared = tab.wait(f"window.__shared[{place - 1}]")
        assert shared[:2] == [name, kind]
        tab.wait('document.querySelector("[data-viewer-ready]").hidden')
        assert _visible(tab, "[data-viewer-pages]")
        tab.tap(CLOSE)
        _assert_closed(tab)
