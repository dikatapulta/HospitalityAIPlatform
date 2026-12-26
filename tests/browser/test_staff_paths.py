"""Сквозные пути кабинета персонала в браузере против настоящего приложения и базы (#1751).

Приложение — `live` (`tests/browser/live.py`). Сотрудник — менеджер сида с паролем,
входит обычной формой. Итог — в базе (канон модуля внутри контекста отеля) или на экране
после перезагрузки страницы, то есть то, что сервер сохранил.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hospitality.modules.requests import api as requests_api
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_guest_paths import PDF
from tests.test_file_icons import make_sign

pytestmark = pytest.mark.browser


def staff_login(tab: Tab, live: Live) -> None:
    """Менеджер сида входит логином и паролем, как в отеле."""
    manager = live.staff[0]
    login = f"/staff/{live.slug}/login"
    tab.forget(live.base)
    tab.goto(live.base + login)
    tab.type("#login", manager["login"])
    tab.type("#password", manager["password"])
    tab.tap('button[type="submit"]')
    tab.wait(f'location.pathname !== "{login}" && document.readyState === "complete"')


def test_staff_creates_a_request(tab: Tab, live: Live) -> None:
    """Вход → «Новая заявка» → комната, служба, что сделать → «Создать» дважды → одна заявка."""
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/requests/new")
    tab.type("#page-room", "305")
    category = live.housekeeping_category_id
    tab.tap(f'label.chip:has(input[value="{category}"])')
    tab.type("#page-summary", "Принести утюг в 305")
    tab.tap('[data-new-request-form] button[type="submit"]', times=2)
    tab.wait('location.search.includes("created=")')

    page = live.check(lambda: requests_api.list_requests(limit=50, offset=0))
    mine = [r for r in page.items if r.summary == "Принести утюг в 305"]
    assert len(mine) == 1, "двойное «Создать заявку» — две заявки"
    assert (mine[0].room_number, str(mine[0].category_id)) == ("305", category)


def test_staff_memo_draft_keeps_its_file(tab: Tab, live: Live, tmp_path: Path) -> None:
    """Вход → «Новая записка» → заголовок, текст, файл → черновик сохранён с файлом.

    Сохранение черновика не перерисовывает форму: поле заголовка — тот же узел с тем же
    текстом. После перезагрузки файл на месте — его сохранил сервер.
    """
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/memos/new")
    tab.type("#memo-title", "Проверка: записка с файлом")
    tab.type("#memo-body", "Прошу согласовать закупку полотенец.")
    tab.eval('window.__title = document.getElementById("memo-title"); 1')
    paper = tmp_path / "invoice.pdf"
    paper.write_bytes(PDF)
    tab.upload("[data-files-input]", str(paper))
    # Строка файла черновика — не «Загружается…» (у той есть [data-pending-name]).
    done = (
        '[...document.querySelectorAll("[data-files-list] > *")].some((r) =>'
        ' r.textContent.includes("invoice.pdf") && !r.querySelector("[data-pending-name]"))'
    )
    tab.wait(f'location.pathname.endsWith("/edit") && {done}')
    assert tab.eval(
        'window.__title === document.getElementById("memo-title")'
        ' && window.__title.value === "Проверка: записка с файлом"'
    )

    tab.goto(tab.eval("location.href"))
    tab.wait(done)


def test_staff_cabinet_mark_reaches_header_and_login(tab: Tab, live: Live, tmp_path: Path) -> None:
    """«Шаблоны» → «Загрузить» знак → фон и подпись → «Сохранить» → знак в шапке и на входе,
    а не битая картинка; манифест и подпись страницы — отеля (spec 0115)."""

    def tap(selector: str) -> None:
        """Касание с прокруткой к середине экрана: у края кнопку накрывает нижняя панель."""
        tab.eval(f"document.querySelector('{selector}').scrollIntoView({{block: 'center'}})")
        tab.tap(selector)

    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/memos/templates")
    sign = tmp_path / "sign.png"
    sign.write_bytes(make_sign((200, 200)))
    tab.upload("[data-mark-input]", str(sign))
    tab.wait('document.readyState === "complete" && document.querySelector("[data-mark-remove]")')
    tap('label.chip:has(input[value="navy"])')
    tab.type('[name="app_name"]', "Отель А")
    tap('[data-mark-settings] button[type="submit"]')
    title = 'document.querySelector("meta[name=apple-mobile-web-app-title]")?.content'
    tab.wait(f'document.readyState === "complete" && {title} === "Отель А"')
    signs = '[...document.querySelectorAll(".app-brand-sign img")]'
    assert tab.eval(f"{signs}.length") == 2
    tab.wait(f"{signs}.every((image) => image.naturalWidth === 192)")

    tab.forget(live.base)
    tab.goto(f"{live.base}/staff/{live.slug}/login")
    assert tab.eval(f"{signs}.length") == 1
    tab.wait(f"{signs}.every((image) => image.naturalWidth === 192)")
    manifest = tab.eval(
        'fetch(document.querySelector("link[rel=manifest]").href, {credentials: "omit"})'
        ".then((response) => response.json())"
    )
    assert manifest["short_name"] == "Отель А" and len(manifest["icons"]) == 3
    # Приложение ставит браузер — пусть манифест разберёт он сам.
    assert tab.send("Page.getAppManifest")["errors"] == []


def test_staff_phone_background_is_chosen_and_stays_on_the_phone(tab: Tab, live: Live) -> None:
    """«Шаблоны» → «Алматы» → «Сохранить» → рисунок за страницей телефона и на входе, под
    подвалом место; на компьютере, на печати и при «меньше движения» — ничего (spec 0115 §8)."""
    look = """(() => {
        const layer = getComputedStyle(document.body, "::after");
        const page = getComputedStyle(document.querySelector(".page"));
        const shown = layer.display !== "none" && layer.backgroundImage.includes("almaty-");
        return [shown, layer.height, parseFloat(page.paddingBottom)];
    })()"""

    def tap(selector: str) -> None:
        tab.eval(f"document.querySelector('{selector}').scrollIntoView({{block: 'center'}})")
        tab.tap(selector)

    staff_login(tab, live)
    home = f"{live.base}/staff/{live.slug}"
    tab.goto(f"{home}/memos/templates")
    assert tab.eval(look)[0] is False
    room = tab.eval(look)[2]
    tap('.phone-background:has(input[value="almaty"])')
    tap('[data-phone-background-form] button[type="submit"]')
    chosen = 'document.documentElement.dataset.phoneBackground === "almaty"'
    tab.wait(f'document.readyState === "complete" && {chosen}')
    height = tab.eval("innerHeight")
    assert tab.eval(look) == [True, f"{height}px", room + height / 4]

    tab.send("Emulation.setEmulatedMedia", {"media": "print"})
    assert tab.eval(look)[::2] == [False, room]
    calm = [{"name": "prefers-reduced-motion", "value": "reduce"}]
    tab.send("Emulation.setEmulatedMedia", {"media": "", "features": calm})
    assert tab.eval(look)[::2] == [False, room]
    tab.send("Emulation.setEmulatedMedia", {"media": "", "features": []})
    desktop = {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}
    tab.send("Emulation.setDeviceMetricsOverride", desktop)
    assert tab.eval(look)[0] is False

    phone = {"width": tab.WIDTH, "height": tab.HEIGHT, "deviceScaleFactor": 1, "mobile": True}
    tab.send("Emulation.setDeviceMetricsOverride", phone)
    tab.forget(live.base)
    tab.goto(f"{home}/login")
    assert tab.eval(look)[0] is True
