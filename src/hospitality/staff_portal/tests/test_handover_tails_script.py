"""Вкладка «Хвосты»: действие идёт только после принятых полей, а подтверждённое закрытие
перечитывает страницу (`static/handover_tails.js` вместе с `static/memo_confirm.js`, #1562).

«Оплачено» сразу после опечатки в сумме закрывало хвост с прежней суммой, а страница
перезагружалась вместе с ошибкой; «Возвращено гостю» после пароля оставляло хвост на экране
открытым (ревью PR #1820). Скрипты исполняет настоящий node на странице-заглушке — канон
`test_handover_cash_script.py`; сервер-заглушка принимает только цифры, отвечает не сразу, а на
`complete` — как `handover_tails_api.py`. Нет node — тест красный, а не пропущен.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

STATIC = Path(__file__).resolve().parents[1] / "static"

_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const wait = (ms) => new Promise((done) => setTimeout(done, ms));

const body = { dataset: {} };
function target(extra) {
  const listeners = {};
  const classes = new Set();
  return Object.assign({
    dataset: {}, value: "", textContent: "", hidden: false, disabled: false, tagName: "INPUT",
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
    },
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    emit(type, event) {
      return Promise.all((listeners[type] || []).map((run) => run(event || { target: this })));
    },
    hasAttribute(name) { return name in (this.flags || {}); },
    matches: (selector) => selector === "input, select",
    closest(selector) { return (this.near || {})[selector] || null; },
    querySelector: () => null, querySelectorAll: () => [],
    focus() { page.activeElement = this; },
    blur() {
      if (page.activeElement === this) page.activeElement = body;
      if (this.edited) { this.edited = false; this.emit("change"); }
      root.emit("focusout");
    },
  }, extra);
}
const page = target({ activeElement: body });

const saved = { rooms: "305", amount: "15000" };
const details = target({ open: false });
const card = target({ dataset: { id: "7" } });
const field = (name) => target({
  name, value: saved[name], dataset: { tailField: "" },
  near: { "[data-tail]": card, details },
});
const amount = field("amount");
const rooms = field("rooms");
const note = target();
const button = (outcome, confirm) => target({
  tagName: "BUTTON", dataset: { outcome },
  flags: { "data-tail-close": "", ...(confirm ? { "data-confirm": "" } : {}) },
});
const paid = button("paid");
const returned = button("returned", true);
card.querySelector = (selector) => (selector === "[data-tail-note]" ? note : null);
card.querySelectorAll = (selector) =>
  selector === "[data-tail-field]" ? [rooms, amount] : [paid, returned];
const errorBox = target({ hidden: true });
const root = target({
  dataset: { api: "/api", msgFailed: "не сохранилось", msgStale: "изменился" },
  contains: (el) => el !== body,
  querySelector: (selector) => ({
    "[data-error]": errorBox,
    ".is-invalid": [rooms, amount].find((el) => el.classList.contains("is-invalid")),
  })[selector] || null,
  querySelectorAll: (selector) => (selector === "[data-tail]" ? [card] : [note]),
});

const parts = {};
const dialog = target({
  dataset: { api: "/api", msgFailed: "отказ" }, open: false,
  querySelector: (selector) => (parts[selector] = parts[selector] || target()),
  showModal() { this.open = true; }, close() { this.open = false; },
});

const posts = [];
let reloads = 0;
let offline = 0;
let refuseClose = null;
async function fetch(url, request) {
  const sent = JSON.parse(request.body);
  const step = url.split("/").pop();
  posts.push(step === "fields" ? sent.name + "=" + sent.value : step);
  const lost = offline > 0 && offline--;
  await wait(5);
  if (lost) throw new TypeError("Failed to fetch");
  const answer = (ok, status, data) => ({
    ok, status, headers: { get: () => "application/json" }, json: async () => data,
  });
  const refuse = (code, problem) =>
    answer(false, 422, { error: { code, details: [{ problem }] } });
  if (step === "fields") {
    if (/[^0-9]/.test(sent.value)) return refuse("ERR-HANDOVER-004", "amount");
    saved[sent.name] = sent.value;
  }
  if (step === "close" && refuseClose) return refuse(...refuseClose);
  if (step === "begin") return answer(true, 200, { challenge_id: "c", options: null });
  const state = { id: "7", outcome: step === "fields" ? null : "returned" };
  return answer(true, 200, step === "complete" ? { ...state, status: "closed" } : state);
}

page.querySelector = (selector) => (selector === "[data-memo-confirm]" ? dialog : root);
page.getElementById = () => null;
const sandbox = {
  document: page, fetch,
  window: {
    location: { pathname: "/h", search: "?tab=tails", hash: "", reload() { reloads += 1; } },
    history: { replaceState() {} },
    setTimeout,
  },
};
vm.createContext(sandbox);
const [, confirmScript, tailsScript, scenario] = process.argv;
for (const file of [confirmScript, tailsScript]) {
  vm.runInContext(fs.readFileSync(file, "utf8"), sandbox);
}

// Человек вписал и нажал: уход из поля и нажатие идут подряд, ответа сервера он не ждёт.
const type = (el, text) => { el.focus(); el.value = text; el.edited = true; };
async function press(el, hold) {
  el.near = { button: el };
  await page.emit("pointerdown", { target: el });
  if (page.activeElement !== body) page.activeElement.blur();
  if (hold) await wait(hold);
  await page.emit("pointerup", { target: el });
  await el.emit("click");
}
const scenarios = {
  async good() { type(amount, "12000"); await press(paid); },
  async button_keeps_focus() { type(amount, "12000"); await paid.emit("click"); },
  async slow_press() { type(amount, "12000"); await press(paid, 40); },
  async typo() { type(amount, "12OOO"); await press(paid); },
  async typo_fixed() { await scenarios.typo(); type(amount, "12000"); await press(paid); },
  async typo_then_returned() { type(amount, "12OOO"); await press(returned); },
  async network_blinked() { offline = 1; type(amount, "12000"); await press(paid); },
  async network_down() { offline = 9; type(amount, "12000"); await press(paid); },
  async close_refused() {
    refuseClose = ["ERR-PLATFORM-001"];
    type(amount, "12000");
    await press(paid);
  },
  async double_press() { await Promise.all([press(paid), press(paid)]); },
  async edited() { type(amount, "12000"); amount.blur(); },
  async edited_and_typing_next() { type(rooms, "306"); rooms.blur(); type(amount, "12"); },
  async edited_with_note_typed() { note.value = "Звонили"; type(rooms, "306"); rooms.blur(); },
  async rejected_and_next_accepted() {
    type(amount, "12OOO");
    amount.blur();
    type(rooms, "306");
    rooms.blur();
  },
  async returned_with_password() {
    const closing = returned.emit("click");
    await wait(20);
    parts["[data-confirm-password]"].value = "secret";
    await parts["[data-confirm-form]"].emit("submit", { preventDefault() {} });
    await closing;
  },
  async returned_cancelled() {
    const closing = returned.emit("click");
    await wait(20);
    await parts["[data-confirm-cancel]"].emit("click");
    await closing;
  },
};
scenarios[scenario]().then(() => wait(40)).then(() => console.log(JSON.stringify({
  posts, reloads, saved, amount: amount.value,
  error: errorBox.hidden ? "" : errorBox.textContent,
  focus: page.activeElement.name || "", opened: details.open, note: note.value,
})));
"""


def play(scenario: str) -> dict[str, Any]:
    scripts = [str(STATIC / "memo_confirm.js"), str(STATIC / "handover_tails.js")]
    done = subprocess.run(
        ["node", "-e", _HARNESS, *scripts, scenario],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def test_confirmed_close_reloads_the_page() -> None:
    """Окно узнаёт исход по `status` ответа `complete`; закрыли окно — ничего не изменилось."""
    done = play("returned_with_password")
    assert (done["posts"], done["reloads"]) == (["begin", "complete"], 1)
    cancelled = play("returned_cancelled")
    assert (cancelled["posts"], cancelled["reloads"]) == (["begin"], 0)


def test_close_goes_after_the_last_field_is_accepted() -> None:
    """И когда нажатие не увело курсор из поля (Safari на телефоне), и когда кнопку держат
    дольше, чем идёт ответ: перезагрузка после правки не съедает нажатие."""
    for scenario in ("good", "button_keeps_focus", "slow_press"):
        result = play(scenario)
        assert result["posts"] == ["amount=12000", "close"], scenario
        assert (result["reloads"], result["error"]) == (1, ""), scenario


def test_rejected_field_stops_the_close_and_stays_on_screen() -> None:
    for scenario in ("typo", "typo_then_returned"):
        result = play(scenario)
        assert set(result["posts"]) == {"amount=12OOO"} and result["reloads"] == 0, scenario
        assert (result["amount"], result["saved"]["amount"]) == ("12OOO", "15000")
        assert (result["error"], result["focus"], result["opened"]) == (
            "не сохранилось",
            "amount",
            True,
        )
    fixed = play("typo_fixed")
    assert fixed["posts"][-2:] == ["amount=12000", "close"]
    assert (fixed["reloads"], fixed["error"]) == (1, "")


def test_lost_field_is_sent_again_before_the_close() -> None:
    """Связь моргнула — сумма доходит со второго раза; связи нет — хвост не закрывается."""
    assert play("network_blinked")["posts"] == ["amount=12000", "amount=12000", "close"]
    down = play("network_down")
    assert "close" not in down["posts"] and down["error"] == "не сохранилось"


def test_refused_close_keeps_its_error_on_screen() -> None:
    result = play("close_refused")
    assert (result["reloads"], result["error"]) == (0, "не сохранилось")


def test_second_press_does_not_repeat_the_close() -> None:
    assert play("double_press")["posts"] == ["close"]


def test_accepted_field_reloads_only_when_nothing_is_being_typed() -> None:
    """Перезагрузка после правки не стирает вписанное рядом: поле под курсором, примечание,
    отклонённую сумму."""
    assert play("edited")["reloads"] == 1
    for scenario in ("edited_and_typing_next", "edited_with_note_typed"):
        result = play(scenario)
        assert (result["posts"], result["reloads"]) == (["rooms=306"], 0), scenario
    rejected = play("rejected_and_next_accepted")
    assert (rejected["reloads"], rejected["error"]) == (0, "не сохранилось")
    assert (rejected["amount"], rejected["saved"]["rooms"]) == ("12OOO", "306")
