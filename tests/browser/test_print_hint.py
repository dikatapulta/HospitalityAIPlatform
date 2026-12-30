"""Печать записки на телефоне (#1927) против `live`: в приложении iPhone со значка «Домой» вместо
кнопок печати — подсказка открыть страницу в Safari; на время печати страница — в начале, после неё
и после окна файла — на прежнем месте.

Приложение iPhone тест подменяет (`navigator.standalone`), как `test_file_viewer.py`; Safari,
который сбрасывает прокрутку после печати, — сбросом прокрутки руками. Живой iPhone не проверен.
"""

# ruff: noqa: F811

from __future__ import annotations

import pytest

from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_file_viewer import CLOSE, VIEWER
from tests.browser.test_memo_file_sheets import MARKS, _assert_closed, _open_card, _visible
from tests.browser.test_memo_print_files import (
    NO_DIALOG,
    PHOTO,
    _sent_memo,
    desk,  # noqa: F401  (фикстура для pytest)
)
from tests.browser.test_staff_paths import staff_login
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)

pytestmark = pytest.mark.browser

PRINT = "[data-memo-print]"
HINT = ".print-hint"
STATUS = 'document.querySelector("[data-print-hint-status]")'
STANDALONE = 'Object.defineProperty(navigator, "standalone", {value: true});'
CLIPBOARD = """
  window.__copied = [];
  Object.defineProperty(navigator, "clipboard", {value: {writeText: async (text) => {
    if (window.__copyFails) throw new DOMException("denied", "NotAllowedError");
    window.__copied.push(text);
  }}});
"""


def _open_print(tab: Tab, live: Live, *scripts: str) -> str:
    """Страница печати отправленной записки без файлов; ответ — её адрес."""
    memo_id = live.check(lambda: _sent_memo(live, ()))
    for script in (NO_DIALOG, *scripts):
        tab.init_script(script)
    staff_login(tab, live)
    address = f"{live.base}/staff/{live.slug}/memos/{memo_id}/print"
    tab.goto(address)
    tab.wait("document.readyState === 'complete'")
    return address


def test_iphone_app_says_how_to_print_in_safari(tab: Tab, desk: Live) -> None:
    address = _open_print(tab, desk, STANDALONE, CLIPBOARD)
    tab.wait(f"Boolean(document.querySelector({HINT!r}))")
    assert not _visible(tab, PRINT) and _visible(tab, HINT)
    assert tab.eval(f"document.querySelectorAll({HINT!r}).length") == 1
    assert "Safari" in tab.eval(f"document.querySelector({HINT!r}).textContent")
    assert _visible(tab, ".memo-print-tools a[href]")  # «К записке» осталась

    tab.eval('document.querySelector("[data-print-hint-copy]").click(); 1')
    tab.wait(f"!{STATUS}.hidden")
    assert tab.eval("window.__copied") == [address]
    assert tab.eval(f"{STATUS}.textContent") == "Ссылка скопирована — вставьте её в Safari."
    tab.eval("window.__copyFails = true; 1")
    tab.eval('document.querySelector("[data-print-hint-copy]").click(); 1')
    tab.wait(f"{STATUS}.textContent.endsWith({address!r})")


def test_browser_keeps_the_print_buttons(tab: Tab, desk: Live) -> None:
    """Вкладка браузера на телефоне (и Android, и Safari) печатает сама — подсказки нет."""
    _open_print(tab, desk)
    assert _visible(tab, PRINT) and not tab.eval(f"Boolean(document.querySelector({HINT!r}))")


def test_print_starts_at_the_top_and_comes_back(tab: Tab, desk: Live) -> None:
    """Номер записки внизу листа — строка position: fixed: прокрученная страница сдвинула бы его."""
    _open_print(tab, desk)
    tab.eval("window.scrollTo(0, 300); 1")
    assert tab.eval("window.scrollY") == 300
    tab.eval('window.dispatchEvent(new Event("beforeprint")); 1')
    assert tab.eval("window.scrollY") == 0
    tab.eval('window.dispatchEvent(new Event("afterprint")); 1')
    assert tab.eval("window.scrollY") == 300


def test_file_window_returns_the_card_where_it_was(tab: Tab, desk: Live) -> None:
    """Safari после «Печати» из окна файла прокручивает карточку под ним в начало, и ни шаг
    «Назад», ни фокус на ссылке место не возвращают. Здесь так же: окно открыто щелчком скрипта —
    фокуса на ссылке нет, — и `scrollRestoration = "manual"`. Закрыли окно — карточка на месте."""
    _open_card(tab, desk, PHOTO)
    link = ".memo-file-list li:nth-child(1) [data-file-link]"
    tab.eval(f"document.querySelector({link!r}).scrollIntoView({{block: 'center'}}); 1")
    tab.eval('window.__scroll = window.scrollY; history.scrollRestoration = "manual"; 1')
    assert tab.eval("window.__scroll") > 0
    tab.eval(f"document.querySelector({link!r}).click(); 1")
    tab.wait(f"{VIEWER}.open && ({MARKS}).length === 1", timeout=30)
    tab.eval("window.scrollTo(0, 0); 1")
    tab.tap(CLOSE)
    _assert_closed(tab)
