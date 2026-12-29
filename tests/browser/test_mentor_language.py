"""«Русский · Қазақша» (spec 0116 §5, #1619) в браузере против настоящего приложения (`live`).

Переключатель, страницы и база — настоящие; ответы модели «Тренировки» подменяет `fetch` вкладки.
Что видно по каждой строке таблицы §5 на сервере, проверяет
`staff_portal/tests/test_mentor_language.py`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest

from hospitality.ai.mentor.tests.conftest import codex_files
from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.conftest import check_translations
from hospitality.modules.mentor.tests.test_kazakh_lessons import CODEX
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient
from hospitality.platform.staff_team import set_member_ai_consents
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.mentor_words import KK, NOT_TRANSLATED, QUIZ
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_mentor_lesson import _frames, _visible
from tests.browser.test_staff_paths import staff_login

pytestmark = pytest.mark.browser

QUESTION = "Гость у стойки. Что вы сделаете?"
ASKED = _frames(
    ("step", {"language": "ru", "untranslated": True}),
    ("delta", {"text": "Гость у стойки."}),
    ("done", {"answer": QUESTION, "sources": [], "approved": True}),
)
SOURCE = {
    "number": "1",
    "label": "1-бап",
    "title": "Қонақты қарсы алу",
    "language": "kk",
    "anchor": "st-1",
    "unapproved": False,
}
CHECKED = _frames(
    ("delta", {"text": "Баға: дұрыс"}),
    ("delta", {"text": " емес\n"}),
    (
        "done",
        {
            "answer": "Баға: дұрыс емес\nАлдымен амандасу керек еді.",
            "sources": [SOURCE],
            "approved": False,
        },
    ),
)
# Ход «Тренировки» — из очереди `__replies`, остальное (`/language`, `/flags`) — серверу.
# Ответ `/language` — ещё и в sessionStorage: страница после него перечитывается (`_switch`).
FETCH = """
  window.__replies = [];
  window.__flags = [];
  const realFetch = window.fetch;
  const chooseLanguage = async (url, options) => {
    const note = (text) => sessionStorage.setItem("__language", `${options.body} → ${text}`);
    note("ответа нет");
    const response = await realFetch(url, options);
    note(`${response.status} ${await response.clone().text()}`);
    return response;
  };
  window.fetch = async (url, options) => {
    if (String(url).endsWith("/flags")) window.__flags.push(JSON.parse(options.body));
    if (String(url).endsWith("/api/mentor/language")) return chooseLanguage(url, options);
    if (!String(url).includes("/api/mentor/quiz/")) return realFetch(url, options);
    return new Response(window.__replies.shift(),
      { headers: { "Content-Type": "text/event-stream" } });
  };
"""


async def _flags(live: Live, on: bool) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            live.tenant_id,
            lambda config: config.model_copy(
                update={"mentor_enabled": on, "mentor_kazakh_enabled": on}
            ),
        )


@pytest.fixture
def kazakh_hotel(live: Live) -> Iterator[Live]:
    """Казахский у отеля включён, у статьи 1 перевод проверен; на выходе — выключен."""
    manager = uuid.UUID(live.staff[0]["user_id"])

    async def prepare() -> None:
        await _flags(live, on=True)
        await set_member_ai_consents(
            manager, live.tenant_id, [AiRecipient.OPENAI], actor_user_id=manager
        )
        await mentor_api.replace_codex(
            codex_files("Название: Кодекс\n" + CODEX),
            embeddings=None,
            embedding_model=None,
            uploaded_by_user_id=None,
        )
        await check_translations(manager, "1")

    live.check(prepare)
    yield live
    live.check(lambda: _flags(live, on=False))


def _text(selector: str) -> str:
    return f'document.querySelector("{selector}").textContent'


def _switch(tab: Tab, language: str, done: str) -> None:
    """Сменить язык и дождаться `done`; не дождались — в ошибке ответ сервера и подсказка."""
    tab.eval('sessionStorage.removeItem("__language"); 1')
    tab.tap(f'#mentor-language [data-language="{language}"]')
    try:
        tab.wait(done)
    except AssertionError as error:
        answer = tab.eval('sessionStorage.getItem("__language")') or "запрос не ушёл"
        hint = tab.eval('document.querySelector("#mentor-language-hint")?.textContent')
        raise AssertionError(
            f"{error}\nPOST …/mentor/language: {answer}\n#mentor-language-hint: {hint!r}"
        ) from error


def test_employee_switches_to_kazakh(tab: Tab, kazakh_hotel: Live) -> None:
    live = kazakh_hotel
    tab.init_script(FETCH)
    staff_login(tab, live)
    quiz = f"{live.base}/staff/{live.slug}/mentor/quiz"
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(quiz)
        if tab.eval('Boolean(document.querySelector("#mentor-language"))'):
            break
        tab.sleep(1)
    _switch(tab, "kk", f"{_text('.mentor-hello h2')} === {json.dumps(QUIZ[KK]['hello_title'])}")
    pressed = '#mentor-language [aria-pressed="true"]'
    assert tab.eval(f"document.querySelector('{pressed}').dataset.language") == "kk"

    # Статья без перевода: вопрос по-русски, над ним — пометка, пока вопрос не сменился.
    tab.eval(f"window.__replies.push({json.dumps(ASKED)}, {json.dumps(CHECKED)}); 1")
    tab.tap("#quiz-new")
    tab.wait(_visible("#mentor-form"))
    assert tab.eval(_text(".mentor-not-translated")) == NOT_TRANSLATED
    message = 'document.querySelector(".mentor-msg-bot .mentor-text")'
    assert tab.eval(f"[{message}.textContent, {message}.lang]") == [QUESTION, "ru"]

    # «дұрыс емес» — «неверно»: метка красная, счёт — «қате», статья названа по-казахски.
    tab.type("#mentor-text", "Кулемін")
    tab.tap("#mentor-send")
    tab.wait(_visible("#quiz-next"))
    assert tab.eval('document.querySelector(".mentor-grade").className').endswith("grade-bad")
    assert tab.eval(_text(".mentor-source")) == "1-бап Қонақты қарсы алу"
    assert tab.eval(_text('[data-score=\\"wrong\\"]')) == "1"

    # «Неточность» под казахским разбором уходит с языком текста.
    tab.tap(".mentor-flag")
    tab.wait("window.__flags.length === 1")
    assert tab.eval("window.__flags") == [
        {"article_number": "1", "flagged": True, "language": "kk"}
    ]

    tab.goto(f"{live.base}/staff/{live.slug}/mentor/codex")
    tab.wait('Boolean(document.querySelector("#st-1"))')
    assert tab.eval(_text("#st-1 h5 a")) == "1-бап."
    assert tab.eval(_text("#st-2 h5 a")) == "Статья 2."
    _switch(tab, "ru", f'{_text("#st-1 h5 a")} === "Статья 1."')
