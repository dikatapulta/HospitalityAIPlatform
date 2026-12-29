"""Экран «Касса»: фиксация идёт только после принятых полей (`static/handover.js`, #1561).

«Зафиксировать» сразу после опечатки замораживала прежнюю сумму: поле сервер отклонил,
а страница перезагружалась вместе с ошибкой (ревью PR #1732). Скрипт исполняется настоящим
node на странице-заглушке — канон `test_auth_script.py`; сервер-заглушка принимает только
цифры и отвечает не сразу. Нет node — тест красный, а не пропущен.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[1] / "static" / "handover.js"

_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");

const body = { dataset: {} };
const page = { activeElement: body, readyState: "complete" };
function target(extra) {
  const listeners = {};
  const classes = new Set();
  return Object.assign({
    dataset: {}, value: "", textContent: "", hidden: false, disabled: false,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
    },
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    emit(type, event) { return Promise.all((listeners[type] || []).map((run) => run(event))); },
    getAttribute: () => "false",
  }, extra);
}

const saved = { x_cash: "100000", coins: "5" };
const fields = Object.keys(saved).map((name) => target({
  dataset: { field: name }, value: saved[name], tagName: "INPUT", edited: false,
  focus() { page.activeElement = this; },
  blur() {
    page.activeElement = body;
    if (this.edited) { this.edited = false; root.emit("change", { target: this }); }
  },
}));
const [cash, coins] = fields;
const errorBox = target({ hidden: true });
const freeze = target({ dataset: { action: "freeze" } });
const mismatch = target({ dataset: { kind: "mismatch" } });
const root = target({
  dataset: {
    api: "/api/1", shiftDate: "2026-12-01", shiftKey: "day", printHref: "/print/1?auto=1",
    msgFailed: "не сохранилось", msgStale: "изменилась", msgNote: "нужно примечание",
  },
  querySelector: (selector) => ({
    "[data-error]": errorBox,
    ".is-invalid": fields.find((el) => el.classList.contains("is-invalid")),
  })[selector] || null,
  querySelectorAll: (selector) => ({
    "[data-field]": fields, "[data-action]": [freeze], "[data-kind]": [mismatch],
  })[selector] || [],
});

const posts = [];
const opened = [];
let offline = 0;
async function fetch(url, request) {
  const sent = JSON.parse(request.body);
  posts.push(sent.name ? sent.name + "=" + sent.value : url.split("/").pop());
  const lost = offline > 0 && offline--;
  await new Promise((done) => setTimeout(done, 5));
  if (lost) throw new TypeError("Failed to fetch");
  const refuse = (code, problem) => ({
    ok: false, status: 422, json: async () => ({ error: { code, details: [{ problem }] } }),
  });
  if (url.endsWith("/freeze") && saved.coins === "13") {
    return refuse("ERR-HANDOVER-004", "note_required");
  }
  if (sent.name && sent.name !== "kind") {
    if (/[^0-9]/.test(sent.value)) return refuse("ERR-HANDOVER-004", "amount");
    saved[sent.name] = sent.value;
  }
  const view = { values: { ...saved }, cells: {}, checks: {} };
  return { ok: true, status: 200, json: async () => view };
}

vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document: Object.assign(page, { querySelector: () => root }),
  window: {
    location: { href: "https://t/h", search: "", assign: (url) => opened.push(url) },
    setTimeout, addEventListener() {},
  },
  fetch, URL, URLSearchParams, CSS: { escape: (text) => text },
});

// Человек вписал и нажал: уход из поля и нажатие идут подряд, ответа сервера он не ждёт.
const type = (el, text) => { el.focus(); el.value = text; el.edited = true; };
const press = (button) => {
  if (page.activeElement !== body) page.activeElement.blur();
  return button.emit("click");
};
const scenarios = {
  async good() { type(cash, "200000"); await press(freeze); },
  async typo() { type(cash, "2OO000"); await press(freeze); },
  async typo_fixed() { await scenarios.typo(); type(cash, "200000"); await press(freeze); },
  async button_keeps_focus() { type(cash, "200000"); await freeze.emit("click"); },
  async network_blinked() { offline = 1; type(cash, "200000"); await press(freeze); },
  async network_down() { offline = 9; type(cash, "200000"); await press(freeze); },
  async neighbour() {
    type(cash, "2OO000");
    cash.blur();
    type(coins, "7");
    coins.blur();
    await new Promise((done) => setTimeout(done, 60));
  },
  async other_kind() { type(cash, "2OO000"); await press(mismatch); },
  async note_missing() { type(coins, "13"); await press(freeze); },
};
scenarios[process.argv[2]]().then(() => console.log(JSON.stringify({
  posts, opened, saved, shown: fields.map((el) => el.value),
  error: errorBox.hidden ? "" : errorBox.textContent,
  focus: page.activeElement.dataset.field || "",
})));
"""

PRINTED = ["/print/1?auto=1"]  # «Зафиксировать и напечатать» уходит на лист печати (#1563)


def play(scenario: str) -> dict[str, Any]:
    done = subprocess.run(
        ["node", "-e", _HARNESS, str(SCRIPT), scenario],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def test_freeze_goes_after_the_last_field_is_accepted() -> None:
    """И когда нажатие не увело курсор из поля (Safari на телефоне)."""
    for scenario in ("good", "button_keeps_focus"):
        result = play(scenario)
        assert result["posts"] == ["x_cash=200000", "freeze"], scenario
        assert (result["opened"], result["error"]) == (PRINTED, "")


def test_rejected_field_stops_the_freeze_and_stays_on_screen() -> None:
    result = play("typo")
    assert "freeze" not in result["posts"] and result["opened"] == []
    assert result["shown"][0] == "2OO000"  # опечатку видно, прежнее число её не затёрло
    assert (result["error"], result["focus"]) == ("не сохранилось", "x_cash")

    fixed = play("typo_fixed")
    assert fixed["posts"][-2:] == ["x_cash=200000", "freeze"]
    assert (fixed["opened"], fixed["error"]) == (PRINTED, "")


def test_lost_field_is_sent_again_before_the_freeze() -> None:
    """Связь моргнула — сумма доходит со второго раза; связи нет — фиксации тоже нет."""
    blinked = play("network_blinked")
    assert blinked["posts"] == ["x_cash=200000", "x_cash=200000", "freeze"]
    assert (blinked["saved"]["x_cash"], blinked["error"]) == ("200000", "")
    down = play("network_down")
    assert "freeze" not in down["posts"] and down["error"] == "не сохранилось"


def test_next_field_does_not_hide_the_rejected_one() -> None:
    result = play("neighbour")
    assert result["shown"] == ["2OO000", "7"]
    assert (result["saved"]["coins"], result["error"]) == ("7", "не сохранилось")


def test_other_blank_waits_for_the_rejected_field() -> None:
    """Смена вида перезагружает страницу: непринятая сумма пропала бы молча."""
    result = play("other_kind")
    assert "kind=mismatch" not in result["posts"] and result["opened"] == []
    assert result["error"] == "не сохранилось"


def test_missing_note_is_named() -> None:
    assert play("note_missing")["error"] == "нужно примечание"
