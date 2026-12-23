"""Отказ «Разделов отеля» — по-русски (`static/hotel_sections.js`, находка ревью PR #1228).

Сессия суперадмина живёт час, и «Сохранить» после неё показывал английский `message`
конверта «Staff session is missing, invalid or expired». По-русски сервер пишет только
ERR-PLATFORM-013; остальное — текст по коду. Скрипт исполняется настоящим node на
странице-заглушке, как `test_auth_script.py`; нет node — тест красный, а не пропущен.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hospitality.staff_portal.hotel_sections import FAILED_TEXT

SCRIPT = Path(__file__).resolve().parents[1] / "static" / "hotel_sections.js"

# Страница-заглушка: форма разделов без блока «ИИ-помощники»; fetch отвечает отказом из argv.
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");

function element(extra) {
  const listeners = {};
  return Object.assign({
    hidden: true,
    textContent: "",
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    emit(type, event) { return Promise.all((listeners[type] || []).map((run) => run(event))); },
  }, extra);
}

const failed = element();
const parts = {
  "[data-show-all]": element({ checked: true }),
  "[data-section-list]": element(),
  "[data-sections-error]": failed,
  "button[type=submit]": element({ disabled: false }),
};
const form = element({
  dataset: { endpoint: "/staff/hotel-a/api/sections", failed: process.argv[2] },
  querySelector: (selector) => parts[selector],
  querySelectorAll: () => [],
});
const [status, body] = JSON.parse(process.argv[3]);
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document: { querySelector: (selector) => (selector === "[data-hotel-sections]" ? form : null) },
  window: { location: { pathname: "/staff/hotel-a/sections", href: "" } },
  JSON,
  Array,
  fetch: async () => ({
    ok: false,
    status,
    json: async () => (body === null ? JSON.parse("не JSON") : body),
  }),
});
form.emit("submit", { preventDefault() {} });
// Обработчик не отдаёт обещание отправки: итог — после очереди микрозадач.
setTimeout(() => {
  console.log(JSON.stringify({ text: failed.textContent, hidden: failed.hidden }));
}, 0);
"""


def refusal_text(status: int, envelope: dict[str, object] | None) -> str:
    done = subprocess.run(
        ["node", "-e", _HARNESS, str(SCRIPT), FAILED_TEXT, json.dumps([status, envelope])],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    shown = json.loads(done.stdout)
    assert not shown["hidden"]
    text: str = shown["text"]
    return text


def _envelope(code: str, message: str) -> dict[str, object]:
    return {"error": {"code": code, "message": message}}


def test_expired_session_is_told_in_russian() -> None:
    """Час сессии суперадмина прошёл — «войдите заново», а не английский текст сервера."""
    text = refusal_text(
        401, _envelope("ERR-AUTH-002", "Staff session is missing, invalid or expired")
    )
    assert text == "Сессия истекла — войдите заново."


def test_section_required_keeps_server_reason() -> None:
    """ERR-PLATFORM-013 сервер пишет по-русски с причиной — её и показать."""
    reason = "Нельзя скрыть «Очередь заявок»: в неё приходят заявки гостей."
    assert refusal_text(409, _envelope("ERR-PLATFORM-013", reason)) == reason


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("ERR-AUTH-003", "Only the superadmin can do this"),
        ("ERR-PLATFORM-005", "Tenant config is not set: onboarding is not finished"),
        ("ERR-INTERNAL-001", "Internal server error"),
    ],
)
def test_english_server_text_never_reaches_the_screen(code: str, message: str) -> None:
    text = refusal_text(409, _envelope(code, message))
    assert text != message
    assert not any("a" <= letter <= "z" for letter in text.lower())


def test_unknown_refusal_and_broken_answer_show_generic_text() -> None:
    assert refusal_text(500, _envelope("ERR-INTERNAL-001", "Internal server error")) == FAILED_TEXT
    assert refusal_text(502, None) == FAILED_TEXT
