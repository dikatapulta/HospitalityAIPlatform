"""Просмотр файла поверх страницы кабинета (#1782) против настоящего приложения (`live`).

В кабинете с экрана «Домой» на iPhone у открытого файла нет «Назад»: окно обязано закрываться
каждым своим путём и не трогать страницу под ним. Приложение iPhone тест подменяет —
`navigator.standalone` и системное меню `navigator.share`; что настоящий iPhone ведёт себя
так же, он не доказывает: это проверка на живом телефоне.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_guest_paths import PDF
from tests.browser.test_staff_paths import staff_login
from tests.test_file_content import make_png

pytestmark = pytest.mark.browser

IPHONE_APP = """
  Object.defineProperty(navigator, "standalone", {value: true});
  window.__shared = [];
  navigator.canShare = (data) => data.files.length === 1;
  navigator.share = async (data) => {
    if (!navigator.userActivation.isActive) throw new DOMException("late", "NotAllowedError");
    window.__shared.push([data.files[0].name, data.files[0].type, await data.files[0].text()]);
  };
"""
VIEWER = 'document.querySelector("[data-file-viewer]")'
CLOSE = "[data-viewer-close]"
PHOTO_LINK = '[data-files-list] [data-file-view="photo"]'
FILE_LINK = '[data-files-list] [data-file-view="file"]'


def _draft(tab: Tab, live: Live, *files: Path) -> None:
    """Черновик записки с файлами; заголовок после сохранения дописан и ещё не сохранён."""
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/memos/new")
    tab.type("#memo-title", "Поломка")
    tab.type("#memo-body", "Прошу согласовать ремонт.")
    for count, path in enumerate(files, start=1):
        tab.upload("[data-files-input]", str(path))
        tab.wait(f'document.querySelectorAll("[data-files-list] [data-file]").length === {count}')
    tab.type("#memo-title", " крана")
    tab.eval("window.__page = 1; 1")


def _assert_page_untouched(tab: Tab) -> None:
    """Окно закрыто; страница та же, недописанное на месте, лишнего шага «Назад» нет."""
    tab.wait(f"!{VIEWER}.open && history.state === null")
    assert tab.eval("window.__page") == 1, "страница перезагрузилась"
    tab.wait("window.visualViewport.scale < 1.01")
    # Место прокрутки возвращает шаг «Назад» — изредка на мгновение позже, чем масштаб.
    tab.wait("window.scrollY === window.__scroll && window.scrollY > 0")
    assert tab.eval('document.getElementById("memo-title").value') == "Поломка крана"
    assert tab.eval('location.pathname.endsWith("/edit")')


def _tap_link(tab: Tab, selector: str) -> None:
    """Ссылка — в середине экрана: у нижнего края её накрывает панель телефона."""
    tab.eval(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block: 'center'}})")
    tab.eval("window.__scroll = window.scrollY; 1")
    tab.tap(selector)


def _open_photo(tab: Tab) -> None:
    _tap_link(tab, PHOTO_LINK)
    tab.wait(f"{VIEWER}.open")
    tab.wait('document.querySelector("[data-viewer-photo]").naturalWidth > 0')
    tab.wait('document.querySelector("[data-viewer-photo]").getClientRects().length')


def _touch(tab: Tab, x: float, y: float) -> None:
    tab.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    tab.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def _escape(tab: Tab) -> None:
    key: dict[str, Any] = {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27}
    tab.send("Input.dispatchKeyEvent", {"type": "keyDown", **key})
    tab.send("Input.dispatchKeyEvent", {"type": "keyUp", **key})


def _zoom(tab: Tab) -> None:
    """Страница увеличена в 2,5 раза, на экране — середина фото: так её оставляют пальцы.

    Масштаб ставит протокол, а не жест: `Input.synthesizePinchGesture` касанием в Chrome 159
    на Linux (раннер CI) страницу не увеличивает ни при какой скорости (#1901).
    """
    tab.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 2.5})
    tab.wait("window.visualViewport.scale > 2")
    tab.eval(
        'document.querySelector("[data-viewer-photo]")'
        '.scrollIntoView({block: "center", inline: "center"}); 1'
    )
    # Без сдвига по обеим осям тест не заметил бы, что полоса за экраном не идёт.
    tab.wait("window.visualViewport.offsetLeft > 0 && window.visualViewport.offsetTop > 0")
    # Полосу двигают события visualViewport: они приходят до кадра, второй кадр — уже после них.
    tab.eval("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")


def _close_box(tab: Tab) -> dict[str, float]:
    """Крестик в координатах видимой части экрана — с учётом увеличения пальцами."""
    box: dict[str, float] = tab.eval(
        f"""(() => {{ const r = document.querySelector("{CLOSE}").getBoundingClientRect();
        const v = window.visualViewport;
        return {{left: (r.left - v.offsetLeft) * v.scale, top: (r.top - v.offsetTop) * v.scale,
                 right: (r.right - v.offsetLeft) * v.scale, size: r.width * v.scale}}; }})()"""
    )
    return box


@pytest.fixture
def photo(tmp_path: Path) -> Path:
    path = tmp_path / "tap.png"
    path.write_bytes(make_png())
    return path


@pytest.fixture
def paper(tmp_path: Path) -> Path:
    path = tmp_path / "invoice.pdf"
    path.write_bytes(PDF)
    return path


def test_photo_closes_every_way_and_keeps_the_draft(tab: Tab, live: Live, photo: Path) -> None:
    """Фото из черновика: крестик, нажатие мимо, «Назад», Esc — и черновик под окном цел."""
    _draft(tab, live, photo)

    _open_photo(tab)
    box = _close_box(tab)
    assert box["size"] >= 44
    assert box["top"] >= 0 and box["right"] <= Tab.WIDTH
    tab.tap(CLOSE)
    _assert_page_untouched(tab)

    _open_photo(tab)
    _touch(tab, Tab.WIDTH / 2, Tab.HEIGHT - 20)
    _assert_page_untouched(tab)

    _open_photo(tab)
    tab.eval("history.back()")
    _assert_page_untouched(tab)

    _open_photo(tab)
    _escape(tab)
    _assert_page_untouched(tab)


def test_zoomed_photo_keeps_the_close_button_in_sight(tab: Tab, live: Live, photo: Path) -> None:
    """Увеличили пальцами — крестик в видимой части экрана; закрыли — страница обычного размера."""
    _draft(tab, live, photo)
    _open_photo(tab)
    _zoom(tab)
    box = _close_box(tab)
    assert box["size"] >= 44
    assert box["left"] >= 0 and box["top"] >= 0
    assert box["right"] <= Tab.WIDTH + 1

    tab.eval(f'document.querySelector("{CLOSE}").click()')
    _assert_page_untouched(tab)


def test_document_in_the_iphone_app_goes_to_the_share_menu(
    tab: Tab, live: Live, paper: Path
) -> None:
    """PDF в приложении iPhone: файл — в системное меню со своим именем; сбой — словами в окне."""
    tab.init_script(IPHONE_APP)
    _draft(tab, live, paper)

    _tap_link(tab, FILE_LINK)
    tab.tap("[data-viewer-share]")
    name, kind, text = tab.wait("window.__shared[0]")
    assert (name, kind) == ("invoice.pdf", "application/pdf")
    assert text.startswith("%PDF")
    tab.tap(CLOSE)
    _assert_page_untouched(tab)

    # Сессия кончилась: вместо файла — страница входа с кодом 200.
    tab.eval('window.fetch = async () => new Response("<html>", {status: 200}); 1')
    _tap_link(tab, FILE_LINK)
    tab.wait('document.querySelector("[data-viewer-status]").textContent.startsWith("Файл не")')
    assert not tab.eval('document.querySelector("[data-viewer-share]").getClientRects().length')
    tab.tap(CLOSE)
    _assert_page_untouched(tab)


def test_document_elsewhere_is_downloaded_by_the_browser(tab: Tab, live: Live, paper: Path) -> None:
    """Компьютер, Android и вкладка Safari: ссылка на документ — обычная, окна нет."""
    _draft(tab, live, paper)
    tab.eval(
        'window.addEventListener("click", (event) => {'
        " window.__ours = event.defaultPrevented; event.preventDefault(); }); 1"
    )
    _tap_link(tab, FILE_LINK)
    tab.wait('typeof window.__ours === "boolean"')
    assert tab.eval("window.__ours") is False
    assert not tab.eval(f"{VIEWER}.open")


def test_escape_over_the_request_panel_closes_only_the_photo(tab: Tab, live: Live) -> None:
    """Фото из панели заявки: Esc закрывает фото, а панель под ним остаётся."""
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/requests")
    # Заявки с фото в сиде нет: панель открыта пустой, ссылка на картинку вписана тестом.
    tab.eval(
        'StaffWindows.open("request-panel");'
        'document.querySelector("[data-panel-body]").innerHTML ='
        ' `<a href="/staff/static/icon-192.png" data-file-view="photo" data-file-name="Фото">'
        "Фото</a>`; 1"
    )
    tab.tap("[data-panel-body] a")
    tab.wait(f"{VIEWER}.open")
    _escape(tab)
    tab.wait(f"!{VIEWER}.open")
    assert tab.eval('StaffWindows.isOpen("request-panel")')


def test_demand_photo_opens_in_the_same_window(tab: Tab, live: Live, photo: Path) -> None:
    """Требование объяснения: «Открыть фото» — то же окно, а не голая картинка."""
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/memos/demands/new")
    tab.eval('document.getElementById("demand-employee").selectedIndex = 1; 1')
    tab.upload("#demand-photo", str(photo))
    _tap_link(tab, 'form:has(#demand-photo) button[type="submit"]')
    link = 'a.btn[data-file-view="photo"]'
    tab.wait(f"document.querySelector({json.dumps(link)})")
    _tap_link(tab, link)
    tab.wait('document.querySelector("[data-viewer-photo]").naturalWidth > 0')
    title = 'document.querySelector("[data-viewer-title]").textContent'
    assert tab.eval(title) == "Фото требования"
    tab.tap(CLOSE)
    tab.wait(f"!{VIEWER}.open && history.state === null")
