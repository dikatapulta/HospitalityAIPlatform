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
