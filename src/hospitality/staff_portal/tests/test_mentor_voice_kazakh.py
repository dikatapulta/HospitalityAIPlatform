"""Голос в казахских занятиях (spec 0116 §7, §10 PR 3; issue #1619).

Распознаём на языке занятия, озвучиваем на языке текста; казахский текст звучит, только пока
перевод проверен и казахский у отеля включён; нет голоса — кнопки нет, занятие идёт текстом.
Порт речи — шпион над Fake из `test_mentor_voice.py`, кодекс — из `test_mentor_language.py`: у
статьи 1 перевод проверен, у статьи 2 — нет, у статьи 3 его нет вовсе, глава статьи 4 — проект.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from typing import Any

import pytest

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.conftest import message
from hospitality.shared.ports.speech import SpeechLanguage
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.mentor_voice import _grade_aloud, plain
from hospitality.staff_portal.mentor_words import KK, RU, VOICE
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстуры-реимпорт)
    Portal,
    _mentor_models,
    portal,
)
from hospitality.staff_portal.tests.test_mentor_language import (
    QATE,
    QUESTION,
    SURAQ,
    _choose,
    _configure,
    _kazakh_hotel,
    _page,
    _turn,
)
from hospitality.staff_portal.tests.test_mentor_voice import (  # noqa: F401
    SPOKEN,
    SpySpeech,
    _code,
    _login,
    _speak,
    _state,
    _transcribe,
    speech,
)
from hospitality.staff_portal.tests.test_mentor_voice import (  # noqa: F401  (фикстура-реимпорт)
    VOICE as VOICE_URL,
)

TITLE = "Қонақты қарсы алу"


async def _kazakh_voice(portal: Portal, hotel: PortalHotel) -> tuple[uuid.UUID, str]:
    """Казахский и голос у отеля, вошёл сотрудник с «Қазақша»: `(он, отпечаток статьи 1)`."""
    digest = await _kazakh_hotel(hotel)
    await _configure(hotel.tenant_id, mentor_voice_enabled=True)
    user_id = await _login(portal.client, hotel)
    await _choose(portal, "kk")
    return user_id, digest


async def _spoken(portal: Portal, speech: SpySpeech, target: str, **extra: Any) -> tuple[str, str]:
    """`(язык, текст)` озвучки целиком — со всех кусков."""
    speech.spoken.clear()
    first = await _speak(portal.client, target, **extra)
    assert first.status_code == 200, first.text
    for part in range(1, int(first.headers["x-voice-parts"])):
        await _speak(portal.client, target, part=part, **extra)
    return speech.languages[-1], "\n".join(speech.spoken)


async def test_kazakh_lesson_is_heard_and_spoken_in_kazakh(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    await _kazakh_voice(portal, portal_hotel)
    done = (await _turn(portal, "/quiz/new", {}, SURAQ))[-1][1]
    assert (done["approved"], done["language"]) == (True, "kk")

    page = await _page(portal, "/quiz")
    state = _state(page)
    assert state["shown"] == {"target": "question", "approved": True, "language": "kk"}
    assert state["texts"] == VOICE[KK] and VOICE[KK]["notice"] in page
    assert f">{VOICE[KK]['check_button']}</button>" in page

    assert (await _transcribe(portal.client)).json() == {"text": SPOKEN}
    assert speech.languages == ["kk"]
    assert await _spoken(portal, speech, "question") == (
        "kk",
        f"1-бап бойынша сұрақ, «{TITLE}».\n{SURAQ}",
    )

    done = (await _turn(portal, "/quiz/answer", {"message": "Күлемін"}, QATE))[-1][1]
    assert (done["approved"], done["language"]) == (True, "kk")
    assert _state(await _page(portal, "/quiz"))["shown"] == {
        "target": "verdict",
        "approved": True,
        "language": "kk",
    }
    assert await _spoken(portal, speech, "verdict") == (
        "kk",
        "Қате. Алдымен амандасу керек еді.\nДереккөз — 1-бап, қабылдау стандарты.",
    )


async def test_codex_article_is_read_in_the_language_shown(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Статья 1 показана по-казахски, статья 2 — по-русски: каждую читает свой голос."""
    await _kazakh_voice(portal, portal_hotel)
    page = await _page(portal, "/codex")
    for number, language in (("1", "kk"), ("2", "ru"), ("3", "ru")):
        assert f'mentor-listen" data-article="{number}" data-language="{language}"' in page
    assert 'mentor-listen" data-article="4"' not in page  # глава — проект
    assert VOICE[KK]["codex_notice"] in page and VOICE[KK]["notice"] not in page

    with tenant_context(portal_hotel.tenant_id):
        articles = await mentor_api.get_articles(["1", "2"])
    kazakh, russian = articles["1"].text_in(KK), articles["2"].text_in(RU)
    language, text = await _spoken(portal, speech, "article", article_number="1")
    whole = f"1-бап, «{TITLE}». {kazakh.body} Дереккөз — {kazakh.source}"
    assert (language, text.split()) == ("kk", whole.split())
    language, text = await _spoken(portal, speech, "article", article_number="2")
    whole = f"Статья 2, «{russian.title}». {russian.body} Источник — {russian.source}"
    assert (language, text.split()) == ("ru", whole.split())

    await _choose(portal, "ru")
    language, text = await _spoken(portal, speech, "article", article_number="1")
    assert language == "ru" and text.startswith("Статья 1, ")


async def test_recognition_follows_the_lesson_and_speech_follows_the_text(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Статья без перевода: вопрос читает русский голос, а ответ ждём по-казахски. Язык сменили при
    открытом казахском вопросе: читает его казахский голос, а ответ ждём по-русски."""
    user_id, _ = await _kazakh_voice(portal, portal_hotel)
    with tenant_context(portal_hotel.tenant_id):
        russian = message(QUESTION, mentor_api.MessageRole.ASSISTANT)
        await mentor_api.start_quiz_question(user_id, article_number="2", question=russian)
    assert _state(await _page(portal, "/quiz"))["shown"]["language"] == "ru"
    language, text = await _spoken(portal, speech, "question")
    assert language == "ru" and text.startswith("Вопрос по статье 2, ")
    assert (await _transcribe(portal.client)).status_code == 200
    assert speech.languages[-1] == "kk"

    await _turn(portal, "/quiz/new", {}, SURAQ)
    await _choose(portal, "ru")
    state = _state(await _page(portal, "/quiz"))
    assert state["texts"] == VOICE[RU] and state["shown"]["language"] == "kk"
    assert (await _spoken(portal, speech, "question"))[0] == "kk"
    assert (await _transcribe(portal.client)).status_code == 200
    assert speech.languages[-1] == "ru"


async def test_no_kazakh_voice_leaves_the_lesson_and_recognition(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Голос не поставлен или не принят: о нём экран узнаёт до кнопки, запрос мимо неё — 503."""
    await _kazakh_voice(portal, portal_hotel)
    speech.fake.voice_credits = {SpeechLanguage.RU: ""}
    await _turn(portal, "/quiz/new", {}, SURAQ)
    status = (await portal.client.get(VOICE_URL)).json()
    assert status == {"available": True, "voices": {"ru": ""}}
    assert _code(await _speak(portal.client, "question")) == (503, "ERR-SPEECH-001")
    assert (await _transcribe(portal.client)).json() == {"text": SPOKEN}
    assert (await _turn(portal, "/quiz/answer", {"message": "Күлемін"}, QATE))[-1][0] == "done"


@pytest.mark.parametrize("lost", ["mark", "flag"])
async def test_kazakh_text_is_silent_without_a_checked_translation(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech, lost: str
) -> None:
    """Отметку сняли или казахский у отеля выключили: вопрос снят, прошлый разбор молчит, а статью
    читает русский голос."""

    async def lose() -> None:
        if lost == "flag":
            await _configure(portal_hotel.tenant_id, mentor_kazakh_enabled=False)
            return
        with tenant_context(portal_hotel.tenant_id):
            await mentor_api.unmark_translation(digest)

    _, digest = await _kazakh_voice(portal, portal_hotel)
    await _turn(portal, "/quiz/new", {}, SURAQ)
    await _turn(portal, "/quiz/answer", {"message": "Күлемін"}, QATE)
    await lose()
    assert _code(await _speak(portal.client, "verdict")) == (409, "ERR-MENTOR-008")
    assert _state(await _page(portal, "/quiz"))["shown"]["approved"] is False
    assert (await _spoken(portal, speech, "article", article_number="1"))[0] == "ru"


async def test_lost_translation_closes_the_question_for_the_voice(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    _, digest = await _kazakh_voice(portal, portal_hotel)
    await _turn(portal, "/quiz/new", {}, SURAQ)
    for closed in ("flag", "mark"):
        if closed == "flag":
            await _configure(portal_hotel.tenant_id, mentor_kazakh_enabled=False)
        else:
            await _configure(portal_hotel.tenant_id, mentor_kazakh_enabled=True)
            with tenant_context(portal_hotel.tenant_id):
                await mentor_api.unmark_translation(digest)
        assert _code(await _speak(portal.client, "question")) == (409, "ERR-MENTOR-003"), closed
        assert _code(await _transcribe(portal.client)) == (409, "ERR-MENTOR-003"), closed
        assert _state(await _page(portal, "/quiz"))["shown"] is None, closed
    assert (speech.heard, speech.spoken) == ([], [])


async def test_any_topic_after_translations_keeps_to_approved_chapters(
    portal: Portal, portal_hotel: PortalHotel, speech: SpySpeech
) -> None:
    """Проверенные переводы кончились — с голосом дальше утверждённые главы, а не проект."""
    await _kazakh_voice(portal, portal_hotel)
    turns = [(await _turn(portal, "/quiz/new", {}, SURAQ))[-1][1] for _ in range(3)]
    assert [turn["language"] for turn in turns] == ["kk", "ru", "ru"]
    assert [turn["approved"] for turn in turns] == [True] * 3


def test_kazakh_verdict_is_read_without_markup() -> None:
    assert plain("**Баға:** қате\n- Амандасу керек [Статья 14-1].", KK) == (
        "Баға: қате\nАмандасу керек 14-1-бап."
    )
    for verdict, aloud in (
        ("Баға: жартылай дұрыс\nКүлу керек.", "Жартылай дұрыс. Күлу керек."),
        ("Баға: дұрыс емес. Күлу керек.", "Дұрыс емес. Күлу керек."),
        ("Баға: дұрыс", "Дұрыс. "),
        ("Баға: дұрыс, бірақ күлу керек.", "Баға: дұрыс, бірақ күлу керек."),
        ("Оценка: неверно\nНадо улыбнуться.", "Неверно. Надо улыбнуться."),
    ):
        assert _grade_aloud(verdict) == aloud
