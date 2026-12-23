"""Плашка о привязке: какой текст выбирает `static/passkey_notice.js` (ревью PR #987).

`ok: false` значило одно — «уже подтвердили из другого входа», хотя ключ мог быть погашен
«Сбросить подпись». Теперь у `revoked: true` свой текст — `message` ответа. Скрипт
исполняется настоящим node на странице-заглушке, как `test_auth_script.py`; нет node — тест
красный, а не пропущен.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "static" / "passkey_notice.js"

# Заглушка: одна плашка; argv — кнопка («ack» или «disown») и ответ сервера JSON.
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");

function element(extra) {
  const listeners = {};
  return Object.assign({
    hidden: false,
    textContent: "",
    disabled: false,
    value: "",
    focus() {},
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    emit(type, event) { (listeners[type] || []).forEach((run) => run(event)); },
  }, extra);
}

const status = element({ hidden: true });
const form = element({ hidden: true, querySelector: () => element() });
const parts = {
  "[data-passkey-buttons]": element(),
  "[data-passkey-disown]": form,
  "[data-passkey-status]": status,
  "[data-passkey-ack]": element(),
  "[data-passkey-disown-open]": element(),
};
const notice = element({
  dataset: { ackUrl: "/ack", disownUrl: "/disown" },
  querySelector: (selector) => parts[selector],
  remove() { status.textContent = "removed"; },
});
const root = element({
  dataset: { msgGone: "GONE", msgDisowned: "DISOWNED", msgFailed: "FAILED" },
  querySelectorAll: () => [notice],
});
const answer = JSON.parse(process.argv[3]);
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document: { querySelector: (selector) => (selector === "[data-passkey-notices]" ? root : null) },
  JSON,
  Error,
  String,
  fetch: async () => ({ ok: true, status: 200, json: async () => answer }),
});
if (process.argv[2] === "ack") parts["[data-passkey-ack]"].emit("click");
else form.emit("submit", { preventDefault() {} });
setTimeout(() => console.log(JSON.stringify(status.textContent)), 0);
"""


def shown(button: str, answer: dict[str, bool | str]) -> str:
    done = subprocess.run(
        ["node", "-e", _HARNESS, str(SCRIPT), button, json.dumps(answer)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    text: str = json.loads(done.stdout)
    return text


@pytest.mark.parametrize("button", ["ack", "disown"])
def test_revoked_key_is_not_called_confirmed(button: str) -> None:
    assert shown(button, {"ok": False, "revoked": True, "message": "REVOKED"}) == "REVOKED"


@pytest.mark.parametrize("button", ["ack", "disown"])
def test_banner_closed_elsewhere_keeps_its_text(button: str) -> None:
    assert shown(button, {"ok": False}) == "GONE"


def test_success_paths_are_unchanged() -> None:
    assert shown("ack", {"ok": True}) == "removed"
    assert shown("disown", {"ok": True}) == "DISOWNED"
