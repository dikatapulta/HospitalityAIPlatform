"""«Урок дня» (spec 0114 §6–7, #1617) в браузере против настоящего приложения (`live`).

Страницы, база и «Начать заново» — настоящие; ответы модели подменяет `fetch` вкладки: поток
событий тот же, что отдаёт кабинет (`step`, `delta`, `done`), без единого вызова модели. Ход на
сервере проверяют `ai/mentor/tests/test_lesson.py` и `staff_portal/tests/test_mentor_lesson.py`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest

from hospitality.ai.mentor.tests.conftest import CODEX, codex_files
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient
from hospitality.platform.staff_team import set_member_ai_consents
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import mentor_words
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login

pytestmark = pytest.mark.browser

RULE = "1. Встаньте.\n2. Поздоровайтесь: <b>первым</b>."
STEP = {
    "number": 1,
    "total": 1,
    "article_number": "2",
    "article_label": "Статья 2",
    "article_title": "Встреча гостя у стойки",
    "rule": {"text": RULE, "source": "стандарт службы приёма."},
    "language": "ru",
    "untranslated": False,
}
SOURCE = {
    "number": "2",
    "label": "Статья 2",
    "title": "Встреча гостя у стойки",
    "language": "ru",
    "anchor": "st-2",
    "unapproved": False,
}


def _frames(*events: tuple[str, dict[str, object]]) -> str:
    return "".join(
        f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for kind, data in events
    )


ASKED = _frames(
    ("step", STEP),
    ("delta", {"text": "Гость у стойки."}),
    ("done", {"answer": "Гость у стойки. Что вы сделаете?", "sources": []}),
)
CHECKED = _frames(
    ("delta", {"text": "Оценка: частично верно\n"}),
    (
        "done",
        {
            "answer": "Оценка: частично верно\nНе хватило приветствия.",
            "sources": [SOURCE],
            "completed": True,
            "graded": True,
        },
    ),
)
REFUSED = _frames(("error", {"code": "ERR-AI-003", "message": "Наставник сейчас не отвечает."}))

# Ответы урока — из очереди `__replies`, остальное (`/reset`, флаги) — настоящему серверу.
FETCH = """
  window.__sent = [];
  window.__replies = [];
  const realFetch = window.fetch;
  window.fetch = async (url, options) => {
    if (!String(url).includes("/api/mentor/lesson/")) return realFetch(url, options);
    window.__sent.push([String(url).split("/").pop(), JSON.parse(options.body)]);
    return new Response(window.__replies.shift(),
      { headers: { "Content-Type": "text/event-stream" } });
  };
"""


def _visible(selector: str) -> str:
    return f'Boolean(document.querySelector("{selector}")?.offsetParent)'


async def _switch(live: Live, on: bool) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            live.tenant_id,
            lambda config: config.model_copy(
                update={"mentor_enabled": on, "mentor_lesson_enabled": on}
            ),
        )


@pytest.fixture
def lesson_hotel(live: Live) -> Iterator[Live]:
    """Раздел и урок у отеля, отметка согласия менеджера, глава 2 назначена всем.

    Отель у путей общий (`live`): на выходе урок выключен — его строка над вкладками сдвинула бы
    страницу «Наставника» следующим тестам.
    """
    manager = uuid.UUID(live.staff[0]["user_id"])

    async def prepare() -> None:
        await _switch(live, on=True)
        await set_member_ai_consents(
            manager, live.tenant_id, [AiRecipient.OPENAI], actor_user_id=manager
        )
        await mentor_api.replace_codex(
            codex_files(CODEX), embeddings=None, embedding_model=None, uploaded_by_user_id=None
        )
        await mentor_api.create_lesson_assignment(
            chapter_numbers=[2], service_keys=[], created_by_user_id=None
        )

    live.check(prepare)
    yield live
    live.check(lambda: _switch(live, on=False))


def test_lesson_goes_from_the_rule_to_the_finish(tab: Tab, lesson_hotel: Live) -> None:
    live = lesson_hotel
    tab.init_script(FETCH)
    staff_login(tab, live)
    lesson = f"{live.base}/staff/{live.slug}/mentor/lesson"
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(lesson)
        if tab.eval('Boolean(document.querySelector("#mentor-lesson-state"))'):
            break
        tab.sleep(1)
    tab.wait(_visible("#lesson-start"))
    assert not tab.eval(_visible("#mentor-form")) and not tab.eval(_visible("#lesson-finish"))

    # Модель не ответила: «Дальше» берёт вопрос ещё раз.
    tab.eval(f"window.__replies.push({json.dumps(REFUSED)}, {json.dumps(ASKED)}); 1")
    tab.tap("#lesson-start")
    tab.wait(_visible("#lesson-next"))
    assert tab.eval('document.querySelector(".mentor-cut").textContent').startswith("Наставник")
    tab.tap("#lesson-next")
    tab.wait(_visible("#mentor-form"))

    # Правило — над вопросом, дословно и текстом, а не разметкой; подпись — номер и статья.
    card = 'document.querySelector(".mentor-rule")'
    assert tab.eval(f'{card}.querySelector(".mentor-rule-text").textContent') == RULE
    assert tab.eval(f'{card}.nextElementSibling.matches(".mentor-msg-bot")')
    label = f'{card}.nextElementSibling.querySelector(".mentor-label").textContent'
    assert tab.eval(label) == "Вопрос 1 из 1 · Статья 2, «Встреча гостя у стойки»"

    # Проверка: оценка меткой, урок пройден — внизу ни кнопки, ни поля.
    tab.type("#mentor-text", "Кивну и закончу звонок.")
    tab.eval(f"window.__replies.push({json.dumps(CHECKED)}); 1")
    tab.tap("#mentor-send")
    tab.wait(_visible("#lesson-finish"))
    assert tab.eval('document.querySelector(".mentor-grade").textContent') == "Частично верно"
    assert (
        tab.eval('document.querySelector("#lesson-finish").textContent')
        == (mentor_words.LESSON[mentor_words.RU]["finished"])
    )
    assert not tab.eval(_visible(".mentor-composer"))
    assert tab.eval("window.__sent") == [
        ["question", {}],
        ["question", {}],
        ["answer", {"message": "Кивну и закончу звонок."}],
    ]

    # «Начать заново» стирает ленту с правилом; пройденный урок заново не начинается.
    tab.tap("#mentor-reset")
    tab.wait('!document.querySelector(".mentor-rule, .mentor-msg")')
    assert tab.eval(_visible("#lesson-finish")) and not tab.eval(_visible(".mentor-composer"))
