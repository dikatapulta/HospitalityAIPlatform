"""Тексты отказов в черновике записки (#1700): `static/memo_format.js` и черновик в
`static/memos.js` выбирают текст по коду и причине конверта ошибки.

Сотрудник с надолго открытой страницей видел «ИИ сейчас не отвечает» на истёкшую сессию и
снятую отметку согласия, а на шаблон, удалённый менеджером, — общее «Не получилось» — и
повторял то же самое без толку. Подстрока в тексте скрипта выбор не стережёт, поэтому скрипт
исполняется: настоящий node (он же разбирает JS в `make check`) и страница-заглушка — канон
`test_auth_script.py`. Нет node — тест красный, а не пропущен.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hospitality.staff_portal import memos_texts as texts

STATIC = Path(__file__).resolve().parents[1] / "static"

# Страница-заглушка: любой узел — общий элемент; `root` — блок скрипта с data-msg-* из
# argv, fetch отвечает конвертом ошибки из argv. Нажимается кнопка `click`, ответ — текст
# узла `status`.
_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const [script, rootSelector, dataset, click, status, httpStatus, envelope] = process.argv.slice(1);
const nodes = {};
// data-* узла, которого нет в заглушке, — пустая строка, как у браузера без атрибута.
const data = (values) => new Proxy(values, { get: (all, key) => (key in all ? all[key] : "") });
function element(selector) {
  const listeners = {};
  return {
    dataset: data({}), value: "Текст записки", textContent: "", hidden: false, disabled: false,
    checked: false, selectedOptions: [{ dataset: {} }],
    addEventListener(type, run) { (listeners[type] = listeners[type] || []).push(run); },
    async fire(type) {
      for (const run of listeners[type] || []) await run({ preventDefault() {} });
    },
    querySelector: (inner) => node(inner),
    querySelectorAll: () => [],
    closest: () => node(rootSelector),
  };
}
function node(selector) { return (nodes[selector] = nodes[selector] || element(selector)); }
node(rootSelector).dataset = data(JSON.parse(dataset));
vm.runInNewContext(fs.readFileSync(script, "utf8"), {
  document: {
    querySelector: (selector) => (selector === rootSelector ? node(selector) : null),
    querySelectorAll: () => [],
    documentElement: { classList: { add() {} } },
  },
  window: { history: { replaceState() {} }, location: { assign() {} }, confirm: () => true },
  navigator: {},
  location: { hash: "" },
  fetch: async () => ({
    ok: false,
    status: Number(httpStatus),
    json: async () => ({ error: JSON.parse(envelope) }),
  }),
  JSON,
  FormData: class {},
});
node(click).fire("click").then(() => console.log(JSON.stringify(node(status).textContent)));
"""


def _shown(  # noqa: PLR0913 — что за скрипт и что нажать, одной строкой вызова
    script: str,
    root: str,
    dataset: dict[str, str],
    click: str,
    status: str,
    http_status: int,
    envelope: dict[str, object],
) -> str:
    done = subprocess.run(
        [
            "node",
            "-e",
            _HARNESS,
            str(STATIC / script),
            root,
            json.dumps(dataset),
            click,
            status,
            str(http_status),
            json.dumps(envelope),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    shown: str = json.loads(done.stdout)
    return shown


def _format_refusal(http_status: int, code: str) -> str:
    dataset = {"api": "/api/memos/format", "labelBusy": texts.FORMAT_BUSY}
    dataset |= {f"msg{key.capitalize()}": text for key, text in texts.FORMAT_MESSAGES.items()}
    return _shown(
        "memo_format.js",
        "[data-memo-format]",
        dataset,
        "[data-format-run]",
        "[data-format-status]",
        http_status,
        {"code": code, "message": "x"},
    )


@pytest.mark.parametrize(
    ("http_status", "code", "key"),
    [
        (401, "ERR-AUTH-002", "session"),
        (403, "ERR-AUTH-003", "consent"),
        (429, "ERR-AI-002", "budget"),
        (502, "ERR-AI-007", "incomplete"),
        (503, "ERR-AI-001", "unavailable"),
    ],
)
def test_format_refusal_names_what_happened(http_status: int, code: str, key: str) -> None:
    """Истёкшая сессия и снятая отметка согласия — не «ИИ сейчас не отвечает»."""
    assert _format_refusal(http_status, code) == texts.FORMAT_MESSAGES[key]


def test_deleted_template_is_named_on_save() -> None:
    """Шаблон удалили, пока черновик открыт: «Сохранить» и «Отправить…» получают 422
    `unknown_template` — текст называет причину и выход, а не общее «Не получилось»."""
    dataset = {"api": "/api/memos"}
    dataset |= {
        "msg" + "".join(part.capitalize() for part in key.split("_")): text
        for key, text in texts.MESSAGES.items()
    }
    envelope: dict[str, object] = {
        "code": "ERR-PLATFORM-002",
        "message": "x",
        "details": [{"field": "template_key", "reason": "unknown_template"}],
    }
    shown = _shown(
        "memos.js",
        "[data-memo-draft]",
        dataset,
        "[data-draft-save]",
        "[data-draft-status]",
        422,
        envelope,
    )
    assert shown == texts.MESSAGES["template_gone"]
