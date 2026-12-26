"""Голос «Тренировки» (spec 0110 §5, #1615) в браузере против настоящего приложения (`live`).

Микрофона в headless Chrome нет: `getUserMedia` отдаёт тихий поток Web Audio, а запись
(MediaRecorder), отправка звука, CSP страницы и воспроизведение — настоящие; речь — Fake-
адаптер приложения. Запись и автозвук на iPhone тест не доказывает — это проба на телефонах
(#1616).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid

import pytest

from hospitality.ai.mentor.tests.conftest import CODEX, codex_files
from hospitality.integrations.speech.fake import DEFAULT_TRANSCRIPT, DEFAULT_VOICES
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient
from hospitality.platform.staff_team import set_member_ai_consents
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.speech import SpeechLanguage
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.mentor_words import KK, RU, VOICE
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_mentor_language import kazakh_hotel  # noqa: F401  (фикстура-реимпорт)
from tests.browser.test_staff_paths import staff_login

pytestmark = pytest.mark.browser

MICROPHONE = """
  window.__tracks = [];
  navigator.mediaDevices.getUserMedia = async () => {
    const stream = new AudioContext().createMediaStreamDestination().stream;
    window.__tracks.push(...stream.getTracks());
    return stream;
  };
  const RealAudio = window.Audio;
  window.Audio = function () { window.__player = new RealAudio(); return window.__player; };
"""
TEXTS = VOICE[RU]
STATUS = 'document.querySelector("#voice-status").textContent'
ANSWER, LISTEN = "#voice-answer", ".mentor-msg .mentor-listen"
CHAPTER = "### Глава 2. Администратор"


def _open_voice(live: Live) -> None:
    """Раздел и голос у отеля, отметки менеджера, открытый вопрос по утверждённой статье 2."""
    manager = uuid.UUID(live.staff[0]["user_id"])
    codex = CODEX.replace(CHAPTER, f"{CHAPTER}\nУтверждена: 01.12.2026, руководитель тренингов")

    async def prepare() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(
                    update={"mentor_enabled": True, "mentor_voice_enabled": True}
                ),
            )
        await set_member_ai_consents(
            manager,
            live.tenant_id,
            [AiRecipient.OPENAI, AiRecipient.VOICE],
            actor_user_id=manager,
        )
        await mentor_api.replace_codex(
            codex_files(codex), embeddings=None, embedding_model=None, uploaded_by_user_id=None
        )
        await mentor_api.start_quiz_question(
            manager,
            article_number="2",
            question=mentor_api.NewMentorMessage(
                role=mentor_api.MessageRole.ASSISTANT,
                text="Гость подошёл к стойке. Что вы сделаете?",
                created_at=utc_now(),
            ),
        )

    live.check(prepare)


def test_answer_by_voice_and_listen(tab: Tab, live: Live) -> None:
    _open_voice(live)
    tab.init_script(MICROPHONE)
    staff_login(tab, live)
    # Приложение видит новую настройку отеля не сразу — кэш конфига другого процесса.
    for _ in range(8):
        tab.goto(f"{live.base}/staff/{live.slug}/mentor/quiz")
        if tab.eval('Boolean(document.querySelector("#mentor-voice-state"))'):
            break
        tab.sleep(1)
    tab.wait(f'!document.querySelector("{ANSWER}").hidden')
    assert tab.eval(STATUS) == TEXTS["notice"]

    # Запись: микрофон включён до «Стоп», текст ложится за написанным руками.
    tab.type("#mentor-text", "Сначала кивну.")
    tab.tap(ANSWER)
    tab.wait(f'document.querySelector("{ANSWER}").textContent.includes("Стоп")')
    assert tab.eval(STATUS) == TEXTS["recording"]
    tab.sleep(0.6)
    tab.tap(ANSWER)
    tab.wait(f'{STATUS} === "{TEXTS["check"]}"')
    field = 'document.querySelector("#mentor-text").value'
    assert tab.eval(field) == f"Сначала кивну. {DEFAULT_TRANSCRIPT}"
    assert tab.eval('__tracks.every((track) => track.readyState === "ended")'), "микрофон включён"
    assert not tab.eval('document.querySelector(".mentor-msg-user")'), "ответ ушёл сам"

    # Повторная запись заменяет прошлую, если её не правили.
    tab.tap(ANSWER)
    tab.wait(f'document.querySelector("{ANSWER}").textContent.includes("Стоп")')
    tab.sleep(0.4)
    tab.tap(ANSWER)
    tab.wait(f'{STATUS} === "{TEXTS["check"]}"')
    assert tab.eval(field) == f"Сначала кивну. {DEFAULT_TRANSCRIPT}"

    # «Прослушать» под настоящим CSP страницы: звук идёт, второе нажатие останавливает.
    tab.tap(LISTEN)
    tab.wait("__player.duration > 1 && __player.currentTime > 0 && !__player.paused")
    assert tab.eval(f'document.querySelector("{LISTEN}").getAttribute("aria-pressed")') == "true"
    tab.tap(LISTEN)
    tab.wait("__player.paused")
    assert tab.eval(f'document.querySelector("{LISTEN}").textContent') == TEXTS["listen"]

    # Сервис отказал: кнопки скрыты, поле и «Проверить» остаются.
    tab.eval(
        "window.__fetch = window.fetch; window.fetch = async (url, options) =>"
        ' String(url).includes("/voice") ? new Response(\'{"error": {"code": "ERR-SPEECH-002"}}\','
        " {status: 503}) : window.__fetch(url, options); 1"
    )
    tab.tap(LISTEN)
    tab.wait(f'document.querySelector("{ANSWER}").hidden')
    assert tab.eval(STATUS) == TEXTS["unavailable"]
    assert tab.eval(f'document.querySelector("{LISTEN}").hidden')
    assert tab.eval('!document.querySelector("#mentor-form").hidden')
    assert not tab.eval('document.querySelector("#mentor-send").disabled')


# Сервис речи, у которого казахский голос не поставлен, — ответ `GET …/voice` вкладке.
NO_KAZAKH_VOICE = """
  const realFetch = window.fetch;
  window.fetch = async (url, options) => String(url).endsWith("/api/mentor/voice")
    ? new Response('{"available": true, "voices": {"ru": ""}}') : realFetch(url, options);
"""


def test_kazakh_voice_is_credited_and_its_absence_hides_listen(
    tab: Tab, kazakh_hotel: Live
) -> None:
    """«Кодекс» (spec 0116 §7): статья 1 — по-казахски, статья 3 той же главы — по-русски."""
    live = kazakh_hotel
    manager = uuid.UUID(live.staff[0]["user_id"])

    async def prepare() -> None:
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"mentor_voice_enabled": True}),
            )
        await set_member_ai_consents(
            manager,
            live.tenant_id,
            [AiRecipient.OPENAI, AiRecipient.VOICE],
            actor_user_id=manager,
        )
        with tenant_context(live.tenant_id):
            await mentor_api.set_learner_language(manager, mentor_api.LearnerLanguage.KK)

    def hidden(article: str) -> bool:
        button = f"document.querySelector('.mentor-listen[data-article=\"{article}\"]')"
        return bool(tab.eval(f"{button}.hidden"))

    live.check(prepare)
    staff_login(tab, live)
    codex = f"{live.base}/staff/{live.slug}/mentor/codex"
    credit = 'document.querySelector("#voice-credit")'
    for _ in range(8):  # кэш конфига другого процесса
        tab.goto(codex)
        if tab.eval("Boolean(document.querySelector('.mentor-listen[data-language=\"kk\"]'))"):
            break
        tab.sleep(1)
    tab.wait(f"!{credit}.hidden")
    said = VOICE[KK]["credit"].replace("{credit}", DEFAULT_VOICES[SpeechLanguage.KK])
    assert tab.eval(f"{credit}.textContent") == said
    assert (hidden("1"), hidden("3")) == (False, False)

    tab.init_script(NO_KAZAKH_VOICE)
    tab.goto(codex)
    tab.wait("!document.querySelector('.mentor-listen[data-article=\"3\"]').hidden")
    assert hidden("1") and tab.eval(f"{credit}.hidden")
