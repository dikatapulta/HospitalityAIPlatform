"""«Пройти ещё раз» после экзамена (`static/mentor_exam.js`, #1218).

Назначенный экзамен не сдан — повтор обязан идти тем же назначением (`assignment_id`):
кнопка экзамена для себя начинала бы попытку по всему кодексу, которая в итоги менеджера
не идёт, и сотрудник считал бы, что пересдал. Скрипт исполняется настоящим node на
странице-заглушке; тексты — из `EXAM_TEXTS` кабинета. Нет node — тест красный.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hospitality.staff_portal import mentor

SCRIPT = Path(mentor.__file__).parent / "static" / "mentor_exam.js"
ASSIGNMENT = "a1b2c3d4-0000-4000-8000-000000000001"
TOPIC = "Глава 2. Администратор"

# Страница-заглушка экзамена: карточка «Назначены вам», выбор темы, чат MentorChat.
# Сценарий — argv: тексты, ход попытки при загрузке, тема, чем начать, сдан ли.
_HARNESS = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const [script, textsJson, startText, card, cardTopic, resumed, topic, how, passedArg] =
  process.argv.slice(1);

// Обработчик клика запускает async-функцию и промис не отдаёт — ждём, пока она дойдёт.
const settle = () => new Promise((done) => setTimeout(done, 20));

function node(extra) {
  const listeners = {};
  return Object.assign({
    children: [], dataset: {}, textContent: "", className: "", hidden: false,
    appendChild(child) { this.children.push(child); child.parent = this; return child; },
    remove() { this.parent.children = this.parent.children.filter((c) => c !== this); },
    addEventListener(type, run) { listeners[type] = run; },
    click() { listeners.click(); return settle(); },
    querySelector() { return node(); },
  }, extra);
}

const progress = (finished, passed) => ({
  attempt_id: "att", turn: 1, answered: finished ? 1 : 0, total: 1, counted: true,
  finished, percent: finished ? (passed ? 100 : 0) : null, passed: finished ? passed : null,
  correct: passed ? 1 : 0, partial: 0, wrong: passed ? 0 : 1, pass_percent: 80,
});
const texts = JSON.parse(textsJson);
const ids = {
  "mentor-exam-state": node({ textContent: JSON.stringify({
    texts, progress: resumed === "resumed" ? progress(false, false) : null, topic,
  }) }),
  "exam-topic": node({ value: "", selectedIndex: 0, options: [{ text: "Весь кодекс" }] }),
  "exam-start": node({ textContent: startText }),
};
const byId = (id) => ids[id] || (ids[id] = node());
const assigned = node({ dataset: { assignment: card, topic: cardTopic } });
const log = node({
  querySelectorAll() { return this.children.slice(); },
});
const started = [];
const chat = {
  root: { dataset: { api: "/api", unavailable: "нет" } },
  log, hello: node(), input: node({ focus() {} }), exam: {},
  isBusy: () => false, setBusy() {}, setOpen() {}, isOpen: () => false, stage() {},
  scrollDown() {},
  call: async () => ({ type: "done", exam: progress(false, false) }),
};
vm.runInNewContext(fs.readFileSync(script, "utf8"), {
  document: {
    getElementById: byId,
    querySelectorAll: (selector) => (selector === ".exam-assigned-start" ? [assigned] : []),
    createElement: () => node(),
  },
  window: { MentorChat: chat, confirm: () => true, matchMedia: () => ({ matches: false }) },
  fetch: async (url, options) => {
    started.push(JSON.parse(options.body));
    return { ok: true, status: 200, json: async () => progress(false, false) };
  },
});

(async () => {
  if (how === "assigned") await assigned.click();
  if (how === "own") await ids["exam-start"].click();
  chat.exam.checked({ exam: progress(true, passedArg === "passed") });
  const card = log.children.find((child) => child.className.startsWith("mentor-result"));
  const again = card.children.find((child) => child.type === "button");
  if (again) await again.click();
  console.log(JSON.stringify({
    start: ids["exam-start"].textContent, again: again ? again.textContent : null, started,
  }));
})();
"""


def _run(*, resumed: bool, topic: str, how: str, passed: bool) -> dict[str, Any]:
    run = subprocess.run(  # noqa: S603 — своя заглушка и свой скрипт
        [  # noqa: S607 — node из PATH, как js_check
            "node",
            "-e",
            _HARNESS,
            str(SCRIPT),
            json.dumps(mentor.EXAM_TEXTS),
            mentor.EXAM_START,
            ASSIGNMENT,
            TOPIC,
            "resumed" if resumed else "fresh",
            topic,
            how,
            "passed" if passed else "failed",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    result: dict[str, Any] = json.loads(run.stdout)
    return result


@pytest.mark.parametrize("resumed", [False, True], ids=["started-here", "after-reload"])
def test_failed_assigned_exam_is_retaken_as_the_same_assignment(resumed: bool) -> None:
    """Не сдан назначенный — «Пройти ещё раз» в карточке итога повторяет назначение, а
    кнопка экзамена для себя не переименована в «Пройти ещё раз». После обновления
    страницы назначенную попытку узнают по теме карточки «Назначены вам»."""
    result = _run(resumed=resumed, topic=TOPIC, how="" if resumed else "assigned", passed=False)
    assert result["again"] == mentor.EXAM_TEXTS["again"]
    assert result["start"] == mentor.EXAM_START
    assert result["started"][-1] == {"assignment_id": ASSIGNMENT}


def test_passed_assigned_exam_offers_no_retake() -> None:
    result = _run(resumed=False, topic=TOPIC, how="assigned", passed=True)
    assert result["again"] is None
    assert result["start"] == mentor.EXAM_START
    assert result["started"] == [{"assignment_id": ASSIGNMENT}]


def test_own_exam_keeps_its_retake_button() -> None:
    """Экзамен для себя — как раньше: его кнопка становится «Пройти ещё раз»."""
    result = _run(resumed=False, topic="Весь кодекс", how="own", passed=False)
    assert result["again"] is None
    assert result["start"] == mentor.EXAM_TEXTS["again"]
    assert result["started"] == [{"chapter_number": None}]
