"""Голос «Наставника» в кабинете (spec 0110 §5, §11; issue #1615).

Кому открыт (флаг отеля, отметка `voice`), что звучит (только показанное сервером и только
утверждённая глава), отказ сервиса речи, лимит и «звука и текста нет в логах». Порт речи —
Fake-адаптер (ADR-007) под шпионом; фикстуры «Наставника» — из `test_mentor.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import re
import uuid
import wave
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from httpx import AsyncClient, Response
from structlog.testing import capture_logs

from hospitality.ai.mentor.tests.conftest import CODEX, codex_files, providers
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient, StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.speech import (
    MAX_AUDIO_BYTES,
    SpeechLanguage,
    SynthesizedSpeech,
    Transcript,
    get_speech,
)
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import ai_consent, mentor_voice, mentor_voice_api, mentor_words
from hospitality.staff_portal.mentor_voice import VoiceTarget, plain, split_parts
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстуры-реимпорт)
    API,
    PAGE,
    SAME_ORIGIN,
    Portal,
    _events,
    _hotel,
    _mentor_models,
    _post,
    portal,
)
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import create_staff_user, unique_login

VOICE = f"{API}/voice"
TEXTS = mentor_words.VOICE[mentor_words.RU]
BOTH = (AiRecipient.OPENAI, AiRecipient.VOICE)
SPOKEN = "Посмотрю на гостя и кивну"
QUESTION = "Гость подошёл к стойке, а вы говорите по телефону. Что вы сделаете?"
# Глава 2 утверждена, глава 1 — проект (spec 0110 §3.2).
CHAPTER = "### Глава 2. Администратор"
APPROVED = CODEX.replace(CHAPTER, f"{CHAPTER}\nУтверждена: 01.12.2026, руководитель тренингов")


class SpySpeech:
    """Порт речи вокруг Fake приложения: помнит, о чём его просили."""

    def __init__(self, fake: Any) -> None:
        self.fake = fake
        self.backend: str = fake.backend
        self.heard: list[tuple[int, str]] = []
        self.spoken: list[str] = []
        self.languages: list[str] = []  # язык каждого вызова — распознавания и озвучки

    async def transcribe(
        self, audio: bytes, content_type: str, language: SpeechLanguage
    ) -> Transcript:
        self.heard.append((len(audio), content_type))
        self.languages.append(language.value)
        transcript: Transcript = await self.fake.transcribe(audio, content_type, language)
        return transcript

    async def synthesize(self, text: str, language: SpeechLanguage) -> SynthesizedSpeech:
        self.spoken.append(text)
        self.languages.append(language.value)
        speech: SynthesizedSpeech = await self.fake.synthesize(text, language)
        return speech

    async def voices(self) -> Mapping[SpeechLanguage, str]:
        voices: Mapping[SpeechLanguage, str] = await self.fake.voices()
        return voices

    async def check(self) -> bool:
        alive: bool = await self.fake.check()
        return alive


@pytest.fixture
def speech(portal: Portal) -> Iterator[SpySpeech]:
    """После `portal`: Fake в обёртке метрик в порт кладёт `create_app` — тест интеграции
    сам не импортирует (P-3, контракт import-linter), а встаёт между обёрткой и Fake."""
    metered: Any = get_speech()
    fake = metered.adapter
    assert fake.backend == "fake"
    fake.transcript_text = SPOKEN
    spy = SpySpeech(fake)
    metered.adapter = spy
    yield spy
    metered.adapter = fake


@pytest.fixture
def one_redis() -> Iterator[None]:
    """Один счётчик лимита на тест: фикстура кабинета отдаёт новый на каждый запрос."""
    fake = FakeRateLimitRedis()
    patcher = pytest.MonkeyPatch()
    patcher.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
    yield
    patcher.undo()


def _wav(seconds: float = 1.0) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b"\0\0" * round(8000 * seconds))
    return buffer.getvalue()


async def _voice_hotel(
    tenant_id: uuid.UUID, *, voice: bool = True, codex: str | None = APPROVED
) -> None:
    await _hotel(tenant_id, codex=False)
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session, tenant_id, lambda c: c.model_copy(update={"mentor_voice_enabled": voice})
        )
    if codex is not None:
        with tenant_context(tenant_id):
            await mentor_api.replace_codex(
                codex_files(codex), embeddings=None, embedding_model=None, uploaded_by_user_id=None
            )


async def _login(
    client: AsyncClient, hotel: PortalHotel, consents: tuple[AiRecipient, ...] = BOTH
) -> uuid.UUID:
    login = unique_login()
    user_id = await create_staff_user(
        login,
        tenant_id=hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name="Әсел",
        ai_consents=consents,
    )
    await submit_login(client, login)
    return user_id


async def _ask_question(portal: Portal, chapter: int | None = 2) -> dict[str, Any]:
    """Вопрос «Тренировки» настоящим ходом; возвращает `done`."""
    portal.answer_with(providers(answer=QUESTION))
    response = await _post(portal.client, "/quiz/new", {"chapter_number": chapter})
    kind, done = _events(response.text)[-1]
    assert kind == "done", response.text
    return done


async def _transcribe(
    client: AsyncClient, audio: bytes | None = None, content_type: str = "audio/wav"
) -> Response:
    return await client.post(
        f"{VOICE}/transcribe",
        content=_wav() if audio is None else audio,
        headers={**SAME_ORIGIN, "content-type": content_type},
    )


async def _speak(client: AsyncClient, target: str, **extra: Any) -> Response:
    response: Response = await _post(client, "/voice/speak", {"target": target, **extra})
    return response


def _code(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


# --- кому открыт ----------------------------------------------------------------------------


async def test_switched_off_voice_is_404_and_has_no_buttons(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id, voice=False)
    await _login(portal.client, portal_hotel)
    await _ask_question(portal)

    assert (await portal.client.get(VOICE)).status_code == 404
    assert (await _transcribe(portal.client)).status_code == 404
    assert (await _speak(portal.client, "question")).status_code == 404
    page = await portal.client.get(f"{PAGE}/quiz")
    assert "mentor-voice-state" not in page.text and 'aria-label="Отправить"' in page.text
    assert "blob:" not in page.headers["content-security-policy"]
    assert (speech.heard, speech.spoken) == ([], [])


@pytest.mark.parametrize(
    "consents",
    [
        (AiRecipient.OPENAI,),
        (AiRecipient.OPENAI, AiRecipient.ANTHROPIC, AiRecipient.ANTHROPIC_HELP),
    ],
)
async def test_without_voice_mark_is_403_before_the_port(
    portal: Portal,
    portal_hotel: PortalHotel,
    speech: SpySpeech,
    consents: tuple[AiRecipient, ...],
) -> None:
    """Отметки провайдеров ИИ голос не открывают: «Тренировка» остаётся текстовой."""
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel, consents)
    await _ask_question(portal)

    assert _code(await portal.client.get(VOICE)) == (403, "ERR-AUTH-003")
    assert _code(await _transcribe(portal.client)) == (403, "ERR-AUTH-003")
    assert _code(await _speak(portal.client, "question")) == (403, "ERR-AUTH-003")
    assert (speech.heard, speech.spoken) == ([], [])
    for tab in ("quiz", "codex"):
        page = await portal.client.get(f"{PAGE}/{tab}")
        assert page.status_code == 200 and "mentor-voice-state" not in page.text


async def test_voice_mark_alone_does_not_open_the_section(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel, (AiRecipient.VOICE,))
    assert _code(await _transcribe(portal.client)) == (403, "ERR-AUTH-003")
    assert (await portal.client.get(f"{PAGE}/quiz")).status_code == 403
    assert speech.heard == []


async def test_recording_needs_same_origin_and_audio_body(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    await _ask_question(portal)

    foreign = await portal.client.post(
        f"{VOICE}/transcribe",
        content=_wav(),
        headers={"origin": "https://evil.example", "content-type": "audio/wav"},
    )
    assert _code(foreign) == (403, "ERR-AUTH-009")
    form = await _transcribe(portal.client, content_type="multipart/form-data; boundary=x")
    assert _code(form) == (403, "ERR-AUTH-009")
    speak = await portal.client.post(f"{VOICE}/speak", json={"target": "question"})
    assert _code(speak) == (403, "ERR-AUTH-009")
    assert (speech.heard, speech.spoken) == ([], [])


async def test_team_shows_voice_mark_only_with_the_flag(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    team = PAGE.replace("/mentor", "/team")
    await _voice_hotel(portal_hotel.tenant_id, voice=False)
    await submit_login(portal.client, portal_hotel.login)
    page = (await portal.client.get(team)).text
    assert 'value="voice"' not in page and "по пункту 2 или 3." in page

    await _voice_hotel(portal_hotel.tenant_id)
    page = (await portal.client.get(team)).text
    assert 'value="voice"' in page and "Голос в «Наставнике»" in page
    assert "по пункту 2, 3 или 5." in page
    everything = [*AiRecipient]
    assert "по пункту 2, 3, 4, 5, 6 или 8." in ai_consent.team_hint(everything)

    saved = await portal.client.post(
        f"{team.replace('/team', '/api/team')}/members/{portal_hotel.user_id}/ai-consent",
        json={"recipients": ["voice"]},
        headers=SAME_ORIGIN,
    )
    assert saved.status_code == 200


# --- «Ответить голосом» ---------------------------------------------------------------------


async def test_recording_becomes_text_and_is_kept_nowhere(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Текст возвращается в поле и в проверку сам не уходит; ни звука, ни текста — ни в
    диалоге, ни в логах."""
    await _voice_hotel(portal_hotel.tenant_id)
    user_id = await _login(portal.client, portal_hotel)
    done = await _ask_question(portal)
    assert done["approved"] is True

    audio = _wav()
    with capture_logs() as logs:
        response = await _transcribe(portal.client, audio, "audio/wav;codecs=1")
    assert response.status_code == 200 and response.json() == {"text": SPOKEN}
    assert response.headers["cache-control"] == "no-store"
    assert speech.heard == [(len(audio), "audio/wav;codecs=1")]

    calls = [log for log in logs if log["event"] == "speech_call"]
    assert len(calls) == 1 and calls[0]["audio_seconds"] == 1.0 and calls[0]["language"] == "ru"
    dumped = json.dumps(logs, ensure_ascii=False, default=str)
    assert SPOKEN not in dumped and "RIFF" not in dumped and str(user_id) not in dumped

    with tenant_context(portal_hotel.tenant_id):
        conversation = await mentor_api.get_conversation(user_id, mentor_api.ConversationMode.QUIZ)
    assert conversation is not None
    assert [m.text for m in conversation.messages] == [QUESTION]
    assert conversation.quiz_question == QUESTION


async def test_voice_answers_only_an_open_question_of_an_approved_chapter(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    assert _code(await _transcribe(portal.client)) == (409, "ERR-MENTOR-003")

    assert (await _ask_question(portal, chapter=1))["approved"] is False
    assert _code(await _transcribe(portal.client)) == (409, "ERR-MENTOR-008")
    assert _code(await _speak(portal.client, "question")) == (409, "ERR-MENTOR-008")
    assert (speech.heard, speech.spoken) == ([], [])


async def test_daily_limit_of_recordings(
    portal: Portal,
    portal_hotel: PortalHotel,
    speech: SpySpeech,
    one_redis: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mentor_voice_api, "VOICE_DAILY_TRANSCRIPTS", 2)
    await _voice_hotel(portal_hotel.tenant_id)
    user_id = await _login(portal.client, portal_hotel)
    await _ask_question(portal)
    assert [(await _transcribe(portal.client)).status_code for _ in range(2)] == [200, 200]
    with capture_logs() as logs:
        assert _code(await _transcribe(portal.client)) == (429, "ERR-MENTOR-009")
    assert len(speech.heard) == 2
    reached = [log for log in logs if log["event"] == "mentor_voice_limit_reached"]
    assert reached[0]["user_id"] == str(user_id)
    # Слушать лимит не мешает: распознавание здесь ни при чём.
    assert (await _speak(portal.client, "question")).status_code == 200


async def test_recording_size_and_type_limits(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Минута звука больше общего предела тела (1 МиБ) проходит, больше 3 МБ — нет."""
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    await _ask_question(portal)
    webm = b"\x1a\x45\xdf\xa3"
    big = await _transcribe(portal.client, webm + b"\0" * (2 * 1024 * 1024), "audio/webm")
    assert big.status_code == 200
    huge = await _transcribe(portal.client, webm + b"\0" * MAX_AUDIO_BYTES, "audio/webm")
    assert _code(huge) == (413, "ERR-PLATFORM-011")
    for audio, content_type in (
        (b"", "audio/webm"),
        (b"not an audio", "audio/webm"),
        (webm, "audio/midi"),
        (_wav(61), "audio/wav"),
    ):
        refused = await _transcribe(portal.client, audio, content_type)
        assert _code(refused) == (422, "ERR-SPEECH-003"), content_type


@pytest.mark.parametrize(
    ("state", "code"), [("unavailable", "ERR-SPEECH-001"), ("busy", "ERR-SPEECH-002")]
)
async def test_speech_outage_is_503_and_the_training_goes_on(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech, state: str, code: str
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    await _ask_question(portal)
    credit = speech.fake.voice_credits[SpeechLanguage.KK]
    alive = {"available": True, "voices": {"ru": "", "kk": credit}}
    assert credit and (await portal.client.get(VOICE)).json() == alive

    setattr(speech.fake, state, True)
    assert _code(await _transcribe(portal.client)) == (503, code)
    assert _code(await _speak(portal.client, "question")) == (503, code)
    # Занятый сервис жив: кнопки вернутся со следующим вопросом.
    down = {"available": False, "voices": {}}
    assert (await portal.client.get(VOICE)).json() == (alive if state == "busy" else down)

    portal.answer_with(providers(answer="Оценка: верно\nТак и надо [Статья 2]."))
    answered = await _post(portal.client, "/quiz/answer", {"message": "Кивну и поздороваюсь"})
    assert _events(answered.text)[-1][0] == "done"


# --- «Прослушать» ---------------------------------------------------------------------------


async def test_question_verdict_and_article_are_spoken_from_the_server(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Вопрос — со статьёй, разбор — с оценкой и источником, статья — дословно (§4, §5)."""
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    await _ask_question(portal)

    asked = await _speak(portal.client, "question")
    assert asked.status_code == 200 and asked.headers["content-type"] == "audio/wav"
    assert asked.content.startswith(b"RIFF") and asked.headers["cache-control"] == "no-store"
    assert asked.headers["x-voice-parts"] == "1"
    assert re.fullmatch(
        rf"Вопрос по статье [23], «.+»\.\n{re.escape(QUESTION)}", speech.spoken.pop()
    )
    assert _code(await _speak(portal.client, "verdict")) == (409, "ERR-MENTOR-008")

    portal.answer_with(
        providers(answer="**Оценка:** частично верно\nКивнули — **верно** [Статья 2].")
    )
    checked = await _post(portal.client, "/quiz/answer", {"message": "Кивну"})
    assert _events(checked.text)[-1][1]["approved"] is True
    assert _code(await _speak(portal.client, "question")) == (409, "ERR-MENTOR-003")
    assert (await _speak(portal.client, "verdict")).status_code == 200
    spoken = speech.spoken.pop()
    assert spoken.startswith("Частично верно. Кивнули — верно статья 2.\nИсточник — статья ")
    assert spoken.endswith(", стандарт службы приёма.")

    with tenant_context(portal_hotel.tenant_id):
        article = (await mentor_api.get_articles(["2"]))["2"]
    first = await _speak(portal.client, "article", article_number="2")
    total = int(first.headers["x-voice-parts"])
    for part in range(1, total):
        await _speak(portal.client, "article", article_number="2", part=part)
    whole = f"Статья 2, «{article.title}». {article.body} Источник — {article.source}"
    assert " ".join(speech.spoken).split() == whole.split()
    beyond = await _speak(portal.client, "article", article_number="2", part=total)
    assert _code(beyond) == (409, "ERR-MENTOR-008")


async def test_only_shown_and_approved_is_spoken(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    for body in (
        {"target": "question", "text": "Произвольный текст"},
        {"text": "Произвольный текст"},
        {"target": "text"},
        {"target": "article"},
        {"target": "question", "article_number": "2"},
        {"target": "article", "article_number": "Произвольный текст"},
    ):
        assert (await _post(portal.client, "/voice/speak", body)).status_code == 422, body
    # Статья проекта и статья, которой в кодексе нет.
    for number in ("1", "99"):
        refused = await _speak(portal.client, "article", article_number=number)
        assert _code(refused) == (409, "ERR-MENTOR-008")
    assert speech.spoken == []


async def test_other_employee_question_is_not_spoken(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech, second_client: AsyncClient
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    await _ask_question(portal)
    await _login(second_client, portal_hotel)
    assert _code(await _speak(second_client, "question")) == (409, "ERR-MENTOR-003")
    assert speech.spoken == []


# --- страницы -------------------------------------------------------------------------------


def _state(page: str) -> dict[str, Any]:
    raw = page.split('id="mentor-voice-state">', 1)[1].split("</script>", 1)[0]
    state: dict[str, Any] = json.loads(raw)
    return state


async def test_quiz_page_knows_what_can_be_spoken(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    response = await portal.client.get(f"{PAGE}/quiz")
    assert "media-src 'self' blob:" in response.headers["content-security-policy"]
    assert "script-src" not in response.headers["content-security-policy"]
    assert TEXTS["notice"] in response.text and ">Проверить</button>" in response.text
    assert _state(response.text)["shown"] is None

    await _ask_question(portal)
    page = (await portal.client.get(f"{PAGE}/quiz")).text
    assert _state(page)["shown"] == {"target": "question", "approved": True, "language": "ru"}
    portal.answer_with(providers(answer="Оценка: верно\nТак и надо [Статья 2]."))
    await _post(portal.client, "/quiz/answer", {"message": "Кивну"})
    page = (await portal.client.get(f"{PAGE}/quiz")).text
    assert _state(page)["shown"] == {"target": "verdict", "approved": True, "language": "ru"}

    await _ask_question(portal, chapter=1)
    page = (await portal.client.get(f"{PAGE}/quiz")).text
    assert _state(page)["shown"] == {"target": "question", "approved": False, "language": "ru"}
    # «Спросить» и «Экзамен» голоса не получают (spec 0110 §10, этапы 2 и 6).
    for tab in ("", "/exam"):
        other = await portal.client.get(f"{PAGE}{tab}")
        assert "mentor-voice-state" not in other.text
        assert "blob:" not in other.headers["content-security-policy"]


async def test_codex_page_offers_only_approved_articles(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _voice_hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel)
    page = await portal.client.get(f"{PAGE}/codex")
    assert "media-src 'self' blob:" in page.headers["content-security-policy"]
    assert page.text.count('mentor-listen" data-article=') == 2
    assert 'mentor-listen" data-article="1"' not in page.text
    assert TEXTS["codex_notice"] in page.text


async def test_any_topic_prefers_approved_chapters_only_with_voice(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """С голосом «Любая тема» спрашивает утверждённое; утверждённых нет — как без голоса."""
    draft_long = CODEX.replace(
        "1. Кодекс описывает стандарты работы.", "1. " + "Кодекс описывает стандарты работы. " * 9
    )
    approved = draft_long.replace(
        CHAPTER, f"{CHAPTER}\nУтверждена: 01.12.2026, руководитель тренингов"
    )
    await _voice_hotel(portal_hotel.tenant_id, codex=approved)
    await _login(portal.client, portal_hotel)
    assert [(await _ask_question(portal, None))["approved"] for _ in range(4)] == [True] * 4

    await _voice_hotel(portal_hotel.tenant_id, codex=f"Статус: проект\n{draft_long}")
    assert (await _ask_question(portal, None))["approved"] is False


# --- текст для чтения вслух -----------------------------------------------------------------


def test_markup_is_not_read_aloud() -> None:
    text = "## Как правильно\n- **Кивнуть** [Статья 14-1]\n• Поздороваться"
    assert plain(text) == "Как правильно\nКивнуть статья 14-1\nПоздороваться"


def test_long_text_is_split_by_sentences_without_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "1. " + "Гостя приветствуют сразу, даже если заняты. " * 40 + "\n2. Коротко."
    parts = split_parts(text)
    assert len(parts) > 2 and all(0 < len(p) <= mentor_voice.PART_MAX_CHARS for p in parts)
    assert " ".join(parts).split() == text.split()
    assert all(part.endswith(".") and not part.endswith("1.") for part in parts)
    monkeypatch.setattr(mentor_voice, "PART_MAX_CHARS", 10)
    assert "".join(split_parts("а" * 25)) == "а" * 25
    assert split_parts("коротко") == ["коротко"]


def test_targets_are_the_contract_of_the_script() -> None:
    assert [target.value for target in VoiceTarget] == ["question", "verdict", "article"]
