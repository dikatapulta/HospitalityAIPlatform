"""Страницы до входа: двойное нажатие — одна отправка (`static/auth.js`, #1222).

Ссылка приглашения и ссылка нового пароля одноразовые: вторая отправка той же формы
получала «Ссылка больше не действует… по ней мог войти другой человек», хотя вошёл сам
сотрудник. Подстрока в тексте скрипта этого не стережёт, поэтому скрипт исполняется:
настоящий node (он же разбирает JS в `make check`) и страница-заглушка с одной формой.
Нет node — тест красный, а не пропущен.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hospitality.staff_portal.rendering import render_page

SCRIPT = Path(__file__).resolve().parents[1] / "static" / "auth.js"

# Страница-заглушка: форма карточки с кнопкой, часы под управлением сценария.
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");

function target() {
  const listeners = {};
  return {
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    emit(type, event) { (listeners[type] || []).forEach((run) => run(event)); },
  };
}

const button = { disabled: process.argv[2] === "restored" };
const form = Object.assign(target(), { querySelectorAll: () => [button] });
const page = target();
const timers = new Map();
const clock = {
  setTimeout(run, ms) { const id = timers.size + 1; timers.set(id, { run, ms }); return id; },
  clearTimeout(id) { timers.delete(id); },
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document: {
    querySelectorAll: (selector) => (selector === ".auth-card form" ? [form] : []),
    getElementById: () => null,
  },
  window: Object.assign(page, clock),
});

const steps = {
  submit() {
    let sent = true;
    form.emit("submit", { preventDefault() { sent = false; } });
    return { sent, disabled: button.disabled };
  },
  loaded() { page.emit("pageshow", { persisted: false }); return { disabled: button.disabled }; },
  back() { page.emit("pageshow", { persisted: true }); return { disabled: button.disabled }; },
  timeout() {
    const due = [...timers.values()];
    timers.clear();
    due.forEach((timer) => timer.run());
    return { disabled: button.disabled };
  },
  state() { return { disabled: button.disabled }; },
};
const out = process.argv[3].split(",").map((name) => steps[name]());
console.log(JSON.stringify({ out, waits: [...timers.values()].map((timer) => timer.ms) }));
"""

SENT = {"sent": True, "disabled": True}
DROPPED = {"sent": False, "disabled": True}
LOCKED = {"disabled": True}
READY = {"disabled": False}


def play(*steps: str, page: str = "fresh") -> dict[str, Any]:
    done = subprocess.run(
        ["node", "-e", _HARNESS, str(SCRIPT), page, ",".join(steps)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def test_second_submit_is_dropped() -> None:
    """Двойной щелчок и Enter вдогонку: уходит одна отправка, кнопка выключена."""
    assert play("state", "submit", "submit", "submit")["out"] == [READY, SENT, DROPPED, DROPPED]


def test_page_loading_after_submit_does_not_open_the_form() -> None:
    """Страница догружается уже после нажатия — это не возврат на неё."""
    assert play("submit", "loaded", "submit")["out"] == [SENT, LOCKED, DROPPED]


def test_back_button_opens_the_form() -> None:
    """Страница вернулась из памяти браузера кнопкой «Назад» — форма снова живая."""
    assert play("submit", "back", "submit", "submit")["out"] == [SENT, READY, SENT, DROPPED]


def test_button_restored_disabled_by_browser_is_enabled() -> None:
    """Firefox помнит выключенную кнопку через перезагрузку страницы."""
    assert play("state", "submit", page="restored")["out"] == [READY, SENT]


def test_page_that_never_left_opens_the_form() -> None:
    """Сеть пропала или загрузку остановили: страница на месте — кнопка не мёртвая.

    Срок много больше ответа сервера: раньше него вторая отправка вернула бы дефект.
    """
    assert play("submit", "timeout", "submit")["out"] == [SENT, READY, SENT]
    waits = play("submit")["waits"]
    assert len(waits) == 1 and waits[0] >= 15_000


def test_late_timer_does_not_open_the_next_submit() -> None:
    """Срок первой отправки, дождавшийся второй (после «Назад»), её не отпускает."""
    result = play("submit", "back", "submit")
    assert result["out"] == [SENT, READY, SENT]
    assert len(result["waits"]) == 1


@pytest.mark.parametrize(
    "template",
    ["invite.html", "reset.html", "login.html", "superadmin_login.html", "hotel_code.html"],
)
def test_entry_form_is_inside_the_guarded_card(template: str) -> None:
    """Скрипт ведёт формы карточки — форма страницы обязана лежать в ней."""
    html = render_page(template, tenant_name="Отель", staff_login="BORM", action="/staff/x")
    card = html.split('<section class="card auth-card">', 1)[1].split("</section>", 1)[0]
    assert card.count("<form") == 1
    assert card.count('<button type="submit"') == 1
    assert "/staff/static/auth.js" in html
