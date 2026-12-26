"""Метка оценки и подпись статьи в чате «Наставника» (`static/mentor_chat.js`, spec 0116 §5).

Скрипт исполняется настоящим node на странице-заглушке «Тренировки» с одним разбором в ленте.
Правило казахской оценки — то же, что у сервера (`ai/mentor/grades.py`): «дұрыс емес» — «қате», а
строка, которая продолжается, — не оценка. Нет node — тест красный.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hospitality.ai.mentor.grades import parse_grade
from hospitality.modules.mentor.api import QuizGrade
from hospitality.staff_portal import mentor

SCRIPT = Path(mentor.__file__).parent / "static" / "mentor_chat.js"
CLASSES = {QuizGrade.CORRECT: "ok", QuizGrade.PARTIAL: "part", QuizGrade.WRONG: "bad"}

# Лента из одного ответа наставника; печатает метку оценки и текст под ней.
_HARNESS = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const [script, verdict] = process.argv.slice(1);

function node(extra) {
  const self = {
    children: [], dataset: {}, className: "", hidden: false, style: {}, lang: "",
    own: "",
    get textContent() { return this.own + this.children.map((c) => c.textContent).join(""); },
    set textContent(value) { this.own = value; this.children = []; },
    appendChild(child) { this.children.push(child); return child; },
    insertBefore(child, before) {
      const at = this.children.indexOf(before);
      this.children.splice(at < 0 ? this.children.length : at, 0, child);
      return child;
    },
    remove() {}, addEventListener() {}, setAttribute() {},
    querySelectorAll() { return []; },
    querySelector(selector) {
      const wanted = selector.replace(".", "");
      return this.children.find((c) => c.className.split(" ").includes(wanted)) || null;
    },
  };
  return Object.defineProperties(self, Object.getOwnPropertyDescriptors(extra || {}));
}

const body = node({ className: "mentor-text", own: verdict });
const message = node({ className: "mentor-msg mentor-msg-bot", children: [body] });
const log = node({
  lastElementChild: message,
  querySelectorAll: () => [message],
  querySelector: () => null,
});
const ids = {
  "mentor-chat": node({ dataset: { mode: "quiz", codex: "/codex", hasCodex: "true" } }),
  "mentor-log": log,
};
const byId = (id) => ids[id] || (ids[id] = node());
vm.runInNewContext(fs.readFileSync(script, "utf8"), {
  document: {
    getElementById: byId,
    createElement: () => node(),
    createTextNode: (text) => node({ own: text }),
    documentElement: { scrollHeight: 0 },
  },
  window: { matchMedia: () => ({ matches: false }), scrollTo() {}, scrollY: 0, innerHeight: 0 },
});
const badge = message.querySelector(".mentor-grade");
console.log(JSON.stringify({
  badge: badge ? badge.textContent : null,
  look: badge ? badge.className : null,
  text: body.textContent,
}));
"""


def _render(verdict: str) -> dict[str, str | None]:
    run = subprocess.run(  # noqa: S603 — своя заглушка и свой скрипт
        ["node", "-e", _HARNESS, str(SCRIPT), verdict],  # noqa: S607 — node из PATH
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    result: dict[str, str | None] = json.loads(run.stdout)
    return result


@pytest.mark.parametrize(
    ("verdict", "badge", "text"),
    [
        ("Оценка: частично верно\nНе хватило.", "Частично верно", "Не хватило."),
        ("Баға: дұрыс\nБәрі солай.", "Дұрыс", "Бәрі солай."),
        ("**Баға: жартылай дұрыс**\nЖетіспеді.", "Жартылай дұрыс", "Жетіспеді."),
        ("Баға: қате. Жоқ.", "Қате", "Жоқ."),
        ("Баға: дұрыс емес\nЖоқ.", "Дұрыс емес", "Жоқ."),
        ("Баға: дұрыс жауап емес", None, "Баға: дұрыс жауап емес"),
        ("Баға: жартылай дұрыс емес", None, "Баға: жартылай дұрыс емес"),
        ("Баға: дұрыс, бірақ толық емес", None, "Баға: дұрыс, бірақ толық емес"),
    ],
)
def test_badge_is_the_grade_the_server_counts(verdict: str, badge: str | None, text: str) -> None:
    shown = _render(verdict)
    assert (shown["badge"], shown["text"]) == (badge, text)
    grade = parse_grade(verdict)
    look = f"mentor-grade mentor-grade-{CLASSES[grade]}" if grade else None
    assert shown["look"] == look
