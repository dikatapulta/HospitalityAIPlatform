"""«Провести по шагам» «Помощника» (spec 0094 §12, #1780) против настоящего приложения (`live`).

Шаги ведёт только скрипт страницы — тест сервера их не видит. Ответ «Помощника» подменён
в `fetch`, как в `test_staff_keyboard.py`, шагами из каталога `ai/staff_help/tours.py`: что
модель называет маршрут, мерят evals, здесь — что делает браузер. Касания — пальцем
(`Tab.tap` бьёт только в незакрытый элемент): плашка шага не накрывает кнопку шага.
"""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from hospitality.ai.staff_help import tours
from hospitality.platform.config import mutate_tenant_config
from hospitality.shared.db import platform_session_scope
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_keyboard import _phone, _switch_help_on

pytestmark = pytest.mark.browser

STATE = """(() => {
  const bar = document.querySelector("[data-help-tour-bar]");
  const target = document.querySelector(".tour-target");
  const key = document.querySelector("[data-staff-help]").dataset.storageKey + ":tour";
  return {path: location.pathname, shown: !bar.hidden,
    count: bar.querySelector("[data-tour-count]").textContent,
    next: !bar.querySelector("[data-tour-next]").hidden,
    done: !bar.querySelector("[data-tour-done]").hidden,
    hint: target ? target.dataset.hint : null, stored: sessionStorage.getItem(key) !== null};
})()"""


def _acks_on(live: Live) -> None:
    async def switch() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"memo_acknowledgements_enabled": True}),
            )

    live.check(switch)


def _step(tab: Tab, number: int, hint: str) -> dict[str, object]:
    """Дождаться шага: рамка у его элемента и плашка «Шаг N из 6»."""
    tab.wait(
        f"(() => {{ const t = document.querySelector('.tour-target'); return t && "
        f"t.dataset.hint === {json.dumps(hint)} && "
        f"!document.querySelector('[data-help-tour-bar]').hidden; }})()"
    )
    state: dict[str, object] = tab.eval(STATE)
    assert state["count"] == f"Шаг {number} из 6", state
    return state


def _open_with_helper(tab: Tab, live: Live, path: str) -> list[dict[str, object]]:
    """Менеджер с телефона на странице с «Помощником»; шаги маршрута для этого отеля."""
    _switch_help_on(live)
    _phone(tab, live)
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(f"{live.base}/staff/{live.slug}{path}")
        if tab.eval('Boolean(document.querySelector("#staff-help"))'):
            break
        tab.sleep(1)
    return [asdict(step) for step in tours.steps_view(tours.TOURS_BY_KEY["memo_write"], live.slug)]


def test_new_memo_is_walked_step_by_step(tab: Tab, live: Live) -> None:
    """Кнопка у ответа → список → черновик → окно «Кто подписывает» → «Готово» плашки."""
    _acks_on(live)
    steps = _open_with_helper(tab, live, "")
    reply = json.dumps({"reply": "Нажмите «Новая записка».", "link": None, "tour": steps})
    tab.eval(f"window.fetch = async () => new Response({json.dumps(reply)}, {{status: 200}}); 1")

    tab.tap(".app-top [data-help-open]")
    tab.type("#staff-help-question", "Как написать записку?")
    tab.tap("[data-help-form] button[type=submit]")
    tab.tap("[data-help-turns] [data-help-tour]")

    first = _step(tab, 1, "memo-new")
    assert first["path"] == f"/staff/{live.slug}/memos" and not first["next"], first
    tab.tap(".tour-target")
    assert _step(tab, 2, "memo-title")["next"]
    tab.type("#memo-title", "Замена графика уборки")
    tab.tap("[data-tour-next]")
    _step(tab, 3, "memo-signers")
    # Обновление страницы посреди маршрута — тот же шаг.
    tab.goto(f"{live.base}/staff/{live.slug}/memos/new")
    _step(tab, 3, "memo-signers")
    tab.tap(".tour-target")
    _step(tab, 4, "memo-signers-done")
    tab.tap("#memo-signers label:has(input[data-recipient]:not(:disabled))")
    tab.tap(".tour-target")
    assert _step(tab, 5, "memo-acks")["next"]
    tab.tap("[data-tour-next]")
    last = _step(tab, 6, "memo-send")
    assert last["done"] and not last["next"], last

    tab.tap("[data-tour-done]")
    tab.wait(
        "document.querySelector('[data-help-tour-bar]').hidden && "
        "!document.querySelector('.tour-target')"
    )
    assert not tab.eval(STATE)["stored"]


def test_leaving_the_route_ends_the_tour(tab: Tab, live: Live) -> None:
    """Ушёл на страницу не своего шага — плашки нет, ход стёрт."""
    steps = _open_with_helper(tab, live, "/memos")
    tab.eval(
        "document.dispatchEvent(new CustomEvent('staff-help-tour', "
        f"{{detail: {json.dumps(steps)}}})); 1"
    )
    _step(tab, 1, "memo-new")
    tab.goto(f"{live.base}/staff/{live.slug}/memos/mine")
    tab.sleep(0.3)
    state = tab.eval(STATE)
    assert not state["shown"] and not state["stored"], state
