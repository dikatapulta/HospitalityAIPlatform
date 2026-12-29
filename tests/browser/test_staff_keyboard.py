"""Окна кабинета над клавиатурой телефона (#1779) против настоящего приложения (`live`).

Клавиатуры в Chrome нет, поэтому тест подменяет `window.visualViewport` — то, чем телефон
о ней говорит. Проверяется раскладка: поле и кнопка внутри видимой части экрана. Что iPhone
сообщает эти числа так же, тест не доказывает — это проверка на живом телефоне.
"""

from __future__ import annotations

import json
import uuid

import pytest

from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient
from hospitality.platform.staff_team import set_member_ai_consents
from hospitality.shared.db import platform_session_scope
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login

pytestmark = pytest.mark.browser

# Видимая часть экрана 390×844 при открытой клавиатуре; iPhone ещё и сдвигает её вниз.
VISIBLE, OFFSET = 420, 90
KEYBOARD = """
  const view = new EventTarget();
  Object.assign(view, {width: innerWidth, height: innerHeight, offsetTop: 0, scale: 1});
  Object.defineProperty(window, "visualViewport", {value: view});
  window.__keyboard = (height, offsetTop) => {
    Object.assign(view, {height: height || innerHeight, offsetTop: offsetTop || 0});
    view.dispatchEvent(new Event("resize"));
    return true;
  };
"""
# Нижняя строка ответа проверяет «с начала»: ответ длиннее видимой части окна.
LONG_ANSWER = "Первая строка ответа.\n" + "\n".join(f"Шаг {n}. Нажмите кнопку." for n in range(40))


def _box(tab: Tab, selector: str) -> tuple[float, float]:
    top, bottom = tab.eval(
        f"(() => {{ const r = document.querySelector({json.dumps(selector)})"
        ".getBoundingClientRect(); return [r.top, r.bottom]; })()"
    )
    return top, bottom


def _assert_above_keyboard(tab: Tab, *selectors: str) -> None:
    for selector in selectors:
        top, bottom = _box(tab, selector)
        assert top >= OFFSET - 1, f"{selector} выше видимой части экрана: {top}"
        assert bottom <= OFFSET + VISIBLE + 1, f"{selector} под клавиатурой: {bottom}"


def _phone(tab: Tab, live: Live) -> None:
    """Менеджер вошёл с телефона; окна встают на место сразу, без анимации."""
    tab.init_script(KEYBOARD)
    still = {"name": "prefers-reduced-motion", "value": "reduce"}
    tab.send("Emulation.setEmulatedMedia", {"features": [still]})
    staff_login(tab, live)


def _switch_help_on(live: Live) -> None:
    """«Помощник» у отеля и отметка согласия менеджера."""
    manager = uuid.UUID(live.staff[0]["user_id"])

    async def switch() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"staff_help_enabled": True}),
            )
        await set_member_ai_consents(
            manager, live.tenant_id, [AiRecipient.ANTHROPIC_HELP], actor_user_id=manager
        )

    live.check(switch)


def test_help_field_stays_above_the_keyboard(tab: Tab, live: Live) -> None:
    """«Помощник»: поле и «Спросить» над клавиатурой; ответ пришёл — она ушла, он виден с начала."""
    _switch_help_on(live)
    _phone(tab, live)
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    home = f"{live.base}/staff/{live.slug}"
    for _ in range(8):
        tab.goto(home)
        if tab.eval('Boolean(document.querySelector("#staff-help"))'):
            break
        tab.sleep(1)
    reply = json.dumps({"reply": LONG_ANSWER, "link": None})
    tab.eval(f"window.fetch = async () => new Response({json.dumps(reply)}, {{status: 200}}); 1")

    tab.tap(".app-top [data-help-open]")
    tab.wait('document.activeElement.id === "staff-help-question"')
    panel = "#staff-help .app-drawer"
    assert _box(tab, panel)[1] == Tab.HEIGHT, "без клавиатуры панель стоит у нижнего края"
    tab.eval(f"__keyboard({VISIBLE}, {OFFSET})")
    field, send = "#staff-help-question", "[data-help-form] button[type=submit]"
    _assert_above_keyboard(tab, "#staff-help-title", field, send)

    tab.type(field, "Как подписать записку?")
    tab.tap(send)
    tab.wait('document.querySelector("[data-help-turns] [data-help-a]")')
    assert not tab.eval('document.activeElement.matches("textarea, input")'), "клавиатура осталась"
    tab.eval("__keyboard()")
    tab.sleep(0.2)
    assert _box(tab, panel)[1] == Tab.HEIGHT
    log_top, log_bottom = _box(tab, "[data-help-log]")
    answer_top, answer_bottom = _box(tab, "[data-help-turns] [data-help-a]")
    assert log_top <= answer_top < log_top + 40, "ответ виден не с первой строки"
    assert answer_bottom > log_bottom, "ответ короче окна — проверка ничего не говорит"


def test_new_request_window_fits_above_the_keyboard(tab: Tab, live: Live) -> None:
    """«Новая заявка» окном: над клавиатурой и кнопка «Создать», и поле, в котором пишут."""
    _phone(tab, live)
    tab.tap(".home-actions-cap [data-new-request-open]")
    field = "#dialog-summary"
    tab.wait(f"document.querySelector({json.dumps(field)})")
    tab.eval(f"document.querySelector({json.dumps(field)}).focus()")
    tab.eval(f"__keyboard({VISIBLE}, {OFFSET})")
    _assert_above_keyboard(tab, "#new-request-title", field, "#new-request-dialog [type=submit]")
    _, body_bottom = _box(tab, "#new-request-dialog .app-window-body")
    assert _box(tab, field)[1] <= body_bottom + 1, "поле ушло под нижние кнопки окна"


MONEY = "[data-memo-monetary]"
# Видны ли нижняя панель и «+» — по стилю, не по месту: «+» на части страниц нет вовсе.
SHOWN = (
    '[".app-bnav", ".app-fab"].map((s) =>'
    ' getComputedStyle(document.querySelector(s)).visibility === "visible")'
)


def _menu_shown(tab: Tab, focus: str = "") -> list[bool]:
    """`focus` — сначала фокус в этот элемент, тем же шагом: возврат панели ещё не начался."""
    shown: list[bool] = tab.eval(
        f"(() => {{ const focus = {json.dumps(focus)};"
        f" if (focus) document.querySelector(focus).focus(); return {SHOWN}; }})()"
    )
    return shown


def test_menu_hides_while_typing(tab: Tab, live: Live) -> None:
    """Пока печатают в поле, нижней панели и «+» нет; галочка их не прячет; кнопка на месте
    панели жмётся с первого касания — панель возвращается не сразу (#1804)."""

    async def files_on() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"memo_attachments_enabled": True}),
            )

    live.check(files_on)
    _phone(tab, live)
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(f"{live.base}/staff/{live.slug}/memos/new")
        if tab.eval(f"Boolean(document.querySelector({json.dumps(MONEY)}))"):
            break
        tab.sleep(1)
    assert _menu_shown(tab) == [True, True]
    tab.type("#memo-title", "Замена графика уборки")
    assert _menu_shown(tab) == [False, False], "меню видно, пока печатают"
    assert _menu_shown(tab, MONEY) == [False, False], "меню вернулось без задержки"
    assert tab.eval(f"document.activeElement.matches({json.dumps(MONEY)})")
    tab.wait(f"{SHOWN}.every(Boolean)", timeout=3)

    # «Сохранить черновик» — там, где стоит панель: касание снимает фокус с поля, панель
    # возвращается, но касание достаётся кнопке.
    tab.type("#memo-body", "Прошу согласовать новый график.")
    save = "[data-draft-save]"
    nav, button = (
        f"document.querySelector({json.dumps(s)}).getBoundingClientRect()"
        for s in (".app-bnav", save)
    )
    under = tab.eval(
        f"(() => {{ const middle = (r) => r.top + r.height / 2; const nav = {nav};"
        f" window.scrollBy(0, middle({button}) - middle(nav));"
        f" const y = middle({button}); return nav.top < y && y < nav.bottom; }})()"
    )
    assert under, "кнопка не под панелью — проверка ничего не говорит"
    tab.tap(save)
    tab.wait('location.pathname.endsWith("/edit")')
