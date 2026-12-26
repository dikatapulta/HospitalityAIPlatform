"""Язык занятия «Русский · Қазақша» в кабинете (spec 0116 §5, §10 PR 2; issue #1619).

Каждая строка таблицы §5 на «Кодексе», «Тренировке» и «Уроке дня», переключатель и его права,
отметка «Неточность» под казахским текстом, голос молчит, флаг выключен — всё по-русски. Модель —
Fake-адаптеры: ни одного платного вызова. Кодекс — из `modules/mentor/tests`: у статьи 1 перевод
проверен, у статьи 2 — нет, у статьи 3 его нет вовсе, глава статьи 4 — проект.
"""

# ruff: noqa: F811

from __future__ import annotations

import html
import json
import re
import string
import uuid
from typing import Any

import pytest

from hospitality.ai.mentor.tests.conftest import codex_files, providers
from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.conftest import check_translations, message
from hospitality.modules.mentor.tests.test_kazakh_lessons import CODEX, KK_FIXED
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient, StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import mentor_words
from hospitality.staff_portal.mentor_words import KK, RU
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстура-реимпорт)
    API,
    PAGE,
    Portal,
    _events,
    _hotel,
    _login,
    _mentor_models,
    _post,
    portal,
)
from tests.test_staff_auth import create_staff_user, unique_login

KAZAKH = re.compile("[әғқңөұүһіӘҒҚҢӨҰҮҺІ]")
SURAQ = "Қонақ келді, ал сіз телефонмен сөйлесіп тұрсыз. Не істейсіз?"
QUESTION = "Гость подошёл, а вы говорите по телефону. Что вы сделаете?"
QATE = "Баға: қате\nАлдымен амандасу керек еді."
SWITCH = 'id="mentor-language"'


async def _configure(tenant_id: uuid.UUID, **flags: bool) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session, tenant_id, lambda config: config.model_copy(update=flags)
        )


async def _upload(tenant_id: uuid.UUID, body: str = CODEX) -> None:
    with tenant_context(tenant_id):
        await mentor_api.replace_codex(
            codex_files("Название: Кодекс\n" + body),
            embeddings=None,
            embedding_model=None,
            uploaded_by_user_id=None,
        )


async def _kazakh_hotel(hotel: PortalHotel, *, checked: bool = True) -> str:
    """Отель с казахским и уроком дня по главе 1; ответ — отпечаток пары статьи 1."""
    await _hotel(hotel.tenant_id, codex=False)
    await _configure(hotel.tenant_id, mentor_kazakh_enabled=True, mentor_lesson_enabled=True)
    await _upload(hotel.tenant_id)
    with tenant_context(hotel.tenant_id):
        await mentor_api.create_lesson_assignment(
            chapter_numbers=[1], service_keys=[], created_by_user_id=None
        )
        article = (await mentor_api.get_articles(["1"]))["1"]
        if checked:
            await check_translations(hotel.user_id, "1")
    assert article.pair_digest is not None
    return article.pair_digest


async def _choose(portal: Portal, language: str) -> None:
    chosen = await _post(portal.client, "/language", {"language": language})
    assert (chosen.status_code, chosen.json()) == (200, {"language": language})


async def _kazakh_employee(portal: Portal, hotel: PortalHotel) -> uuid.UUID:
    portal.client.cookies.clear()
    user_id = await _login(portal.client, hotel, StaffRole.STAFF, name="Анна")
    await _choose(portal, "kk")
    return user_id


async def _page(portal: Portal, tab: str) -> str:
    response = await portal.client.get(f"{PAGE}{tab}")
    assert response.status_code == 200, response.text
    return html.unescape(response.text)


async def _turn(portal: Portal, path: str, body: dict[str, Any], answer: str) -> list[Any]:
    portal.answer_with(providers(answer=answer))
    response = await _post(portal.client, path, body)
    assert response.status_code == 200, response.text
    return _events(response.text)


def _article(page: str, number: str) -> str:
    """Статья «Кодекса» вместе с кнопками под ней."""
    start = page.index(f'id="st-{number}"')
    end = page.find('<article class="kx-art"', start)
    return page[start : end if end > 0 else page.index('id="kx-empty"')]


def _lesson_state(page: str) -> dict[str, Any]:
    match = re.search(r'id="mentor-lesson-state">(.*?)</script>', page, re.S)
    assert match is not None
    return dict(json.loads(match.group(1)))


def _open(page: str) -> bool:
    return 'data-quiz-open="true"' in page


async def test_switch_appears_with_the_first_checked_translation(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Нет проверенных переводов — выбирать нечего; есть — на трёх вкладках, у любого уровня."""
    digest = await _kazakh_hotel(portal_hotel, checked=False)
    for role in (StaffRole.STAFF, StaffRole.MANAGER):
        portal.client.cookies.clear()
        user_id = await _login(portal.client, portal_hotel, role)
        with tenant_context(portal_hotel.tenant_id):
            await mentor_api.unmark_translation(digest)
        assert SWITCH not in await _page(portal, "/quiz")
        with tenant_context(portal_hotel.tenant_id):
            await check_translations(user_id, "1")
        for tab in ("/quiz", "/lesson", "/codex"):
            page = await _page(portal, tab)
            assert SWITCH in page and mentor_words.SWITCH[RU]["hint"] in page, tab
        for tab in ("", "/exam"):  # «Спросить» и «Экзамен» — только по-русски
            assert SWITCH not in await _page(portal, tab), tab


async def test_choice_is_kept_per_employee(portal: Portal, portal_hotel: PortalHotel) -> None:
    await _kazakh_hotel(portal_hotel)
    assert (await _post(portal.client, "/language", {"language": "kk"})).status_code == 401
    await _login(portal.client, portal_hotel, StaffRole.STAFF)
    assert (
        await portal.client.post(f"{API}/language", json={"language": "kk"})
    ).status_code == 403  # CSRF
    for body in ({"language": "en"}, {}, {"language": "kk", "user_id": str(uuid.uuid4())}):
        assert (await _post(portal.client, "/language", body)).status_code == 422, body

    await _choose(portal, "kk")
    page = await _page(portal, "/quiz")
    assert mentor_words.QUIZ[KK]["hello_title"] in page
    assert mentor_words.SWITCH[KK]["hint"] in page
    assert 'data-language="kk" lang="kk" aria-pressed="true"' in page
    assert ">Тренировка</a>" in page  # меню — по-русски
    portal.client.cookies.clear()
    await _login(portal.client, portal_hotel, StaffRole.STAFF, name="Анна")
    assert mentor_words.QUIZ[RU]["hello_title"] in await _page(portal, "/quiz")


async def test_codex_by_state_of_the_translation(portal: Portal, portal_hotel: PortalHotel) -> None:
    """§5, «Кодекс»: проверен — казахский; нет или не проверен — русский с пометкой; глава не
    утверждена — русский и «проект» без пометки. Черновик перевода не виден никому."""
    digest = await _kazakh_hotel(portal_hotel)
    await _kazakh_employee(portal, portal_hotel)
    page = await _page(portal, "/codex")
    note = mentor_words.NOT_TRANSLATED_CODEX
    checked, unchecked, missing, draft = (_article(page, number) for number in "1234")
    assert "1-бап." in checked and "Қонақты қарсы алу" in checked
    assert "Дереккөз: қабылдау стандарты." in checked and "Встреча." not in checked
    assert note not in checked and 'data-language="kk"' in checked
    assert "Статья 2." in unchecked and note in unchecked and "Шағым." not in unchecked
    assert "Статья 3." in missing and note in missing
    assert mentor_words.DRAFT_MARK[KK] in draft and note not in draft
    assert "Такси шақыру" not in page
    assert 'data-language="ru"' in draft

    with tenant_context(portal_hotel.tenant_id):  # отметку сняли — снова по-русски, у всех
        await mentor_api.unmark_translation(digest)
    page = await _page(portal, "/codex")
    assert "Встреча." in _article(page, "1")
    assert not KAZAKH.search(page)


async def test_quiz_in_kazakh(portal: Portal, portal_hotel: PortalHotel) -> None:
    """Вопрос, разбор и слова экрана — по-казахски; открытый вопрос переживает смену языка, а
    снятая отметка его закрывает."""
    digest = await _kazakh_hotel(portal_hotel)
    await _kazakh_employee(portal, portal_hotel)
    events = await _turn(portal, "/quiz/new", {}, SURAQ)
    assert events[0] == ("step", {"language": "kk", "untranslated": False})
    assert events[-1][0] == "done"
    page = await _page(portal, "/quiz")
    assert _open(page) and SURAQ in page
    assert page.count(mentor_words.NOT_TRANSLATED) == 1  # только текст для скрипта
    await _choose(portal, "ru")  # вопрос помнит свой язык
    page = await _page(portal, "/quiz")
    assert _open(page) and mentor_words.QUIZ[RU]["next"] in page

    kind, done = (await _turn(portal, "/quiz/answer", {"message": "Күлемін"}, QATE))[-1]
    assert kind == "done"
    [source] = done["sources"]
    assert (source["label"], source["language"]) == ("1-бап", "kk")
    page = await _page(portal, "/quiz")
    assert "<b>1-бап</b> Қонақты қарсы алу</a>" in page and not _open(page)

    await _choose(portal, "kk")
    await _turn(portal, "/quiz/new", {"chapter_number": 1}, SURAQ)
    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.unmark_translation(digest)
    page = await _page(portal, "/quiz")
    # Под прошлым разбором — снова русское название: казахский текст статьи уже не проверен.
    assert "<b>Статья 1</b> Встреча гостя</a>" in page


async def test_kazakh_question_is_closed_when_the_mark_is_gone(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _kazakh_hotel(portal_hotel)
    await _kazakh_employee(portal, portal_hotel)
    await _turn(portal, "/quiz/new", {}, SURAQ)
    await _upload(portal_hotel.tenant_id, KK_FIXED)  # перевод исправлен и ждёт новой проверки
    assert not _open(await _page(portal, "/quiz"))
    kind, error = (await _turn(portal, "/quiz/answer", {"message": "Жауап"}, QATE))[-1]
    assert (kind, error["code"]) == ("error", mentor_api.ERR_MENTOR_NO_QUIZ_QUESTION)
    # Проверенных переводов у отеля больше нет — и отказ, как весь экран, по-русски.
    assert error["message"] == mentor_words.ERRORS[RU]["closed"]
    with tenant_context(portal_hotel.tenant_id):
        await check_translations(portal_hotel.user_id, "2")
    for path, key in (("/quiz/answer", "closed"), ("/lesson/answer", "lesson_closed")):
        _, error = (await _turn(portal, path, {"message": "Жауап"}, QATE))[-1]
        assert error["message"] == mentor_words.ERRORS[KK][key]


async def test_untranslated_question_keeps_its_note_after_reload(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Статья без перевода: пометка — в событии и у открытого вопроса после обновления. У
    вопроса, заданного по-русски до смены языка, пометки нет: перевод его статьи есть."""
    await _kazakh_hotel(portal_hotel)
    user_id = await _kazakh_employee(portal, portal_hotel)
    with tenant_context(portal_hotel.tenant_id):
        for number in ("1", "2"):
            question = message("?", mentor_api.MessageRole.ASSISTANT)
            await mentor_api.start_quiz_question(user_id, article_number=number, question=question)
    events = await _turn(portal, "/quiz/new", {"chapter_number": 1}, QUESTION)
    assert events[0] == ("step", {"language": "ru", "untranslated": True})
    shown = f'<p class="mentor-not-translated">{mentor_words.NOT_TRANSLATED}</p>'
    assert (await _page(portal, "/quiz")).count(shown) == 1
    await _choose(portal, "ru")
    assert shown not in await _page(portal, "/quiz")

    with tenant_context(portal_hotel.tenant_id):
        question = message(QUESTION, mentor_api.MessageRole.ASSISTANT)
        await mentor_api.start_quiz_question(user_id, article_number="1", question=question)
    await _choose(portal, "kk")
    assert shown not in await _page(portal, "/quiz")


async def test_lesson_in_kazakh(portal: Portal, portal_hotel: PortalHotel) -> None:
    """Правило — казахский текст статьи; статья без перевода идёт по-русски с пометкой."""
    digest = await _kazakh_hotel(portal_hotel)
    await _kazakh_employee(portal, portal_hotel)
    words = mentor_words.LESSON[KK]
    page = await _page(portal, "/lesson")
    assert f">{words['start']}</button>" in page and "2 сұрақ, шамамен екі минут" in page
    assert "Урок дня" in page  # вкладка — по-русски

    step = (await _turn(portal, "/lesson/question", {}, SURAQ))[0][1]
    assert (step["article_label"], step["article_title"]) == ("1-бап", "Қонақты қарсы алу")
    assert step["rule"]["source"] == "қабылдау стандарты."
    assert (step["language"], step["untranslated"]) == ("kk", False)
    state = _lesson_state(await _page(portal, "/lesson"))
    assert state["step"] == step and state["texts"]["rule"] == "Ереже"

    kind, done = (await _turn(portal, "/lesson/answer", {"message": "Күлемін"}, QATE))[-1]
    assert (kind, done["graded"], done["sources"][0]["label"]) == ("done", True, "1-бап")
    step = (await _turn(portal, "/lesson/question", {}, QUESTION))[0][1]
    assert (step["article_label"], step["language"], step["untranslated"]) == (
        "Статья 2",
        "ru",
        True,
    )
    assert _lesson_state(await _page(portal, "/lesson"))["step"] == step

    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.unmark_translation(digest)
    page = await _page(portal, "/lesson")
    assert "<b>Статья 1</b> Встреча гостя</a>" in page  # под вчерашним разбором тоже


async def test_open_kazakh_lesson_question_without_a_mark_is_asked_again(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    digest = await _kazakh_hotel(portal_hotel)
    await _kazakh_employee(portal, portal_hotel)
    await _turn(portal, "/lesson/question", {}, SURAQ)
    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.unmark_translation(digest)
    page = await _page(portal, "/lesson")
    assert not _open(page) and _lesson_state(page)["waiting"] is True
    step = (await _turn(portal, "/lesson/question", {}, QUESTION))[0][1]
    assert (step["article_label"], step["language"]) == ("Статья 1", "ru")


async def test_switched_off_flag_means_russian_everywhere(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Выбор, проверенный перевод и открытые казахские вопросы есть, а флаг выключен: экраны,
    ходы и подписи — по-русски, действия нет."""
    await _kazakh_hotel(portal_hotel)
    await _kazakh_employee(portal, portal_hotel)
    await _turn(portal, "/quiz/new", {}, "Сұрақ")
    await _turn(portal, "/lesson/question", {}, "Сұрақ")
    await _configure(portal_hotel.tenant_id, mentor_kazakh_enabled=False)

    assert (await _post(portal.client, "/language", {"language": "kk"})).status_code == 404
    for path in ("/quiz/answer", "/lesson/answer"):
        kind, error = (await _turn(portal, path, {"message": "Жауап"}, QATE))[-1]
        assert (kind, error["code"]) == ("error", mentor_api.ERR_MENTOR_NO_QUIZ_QUESTION), path
    for tab in ("/quiz", "/lesson", "/codex"):
        page = await _page(portal, tab)
        assert SWITCH not in page and not _open(page), tab
        assert set(KAZAKH.findall(page.replace("Сұрақ", ""))) == set(), tab
    events = await _turn(portal, "/quiz/new", {}, QUESTION)
    assert events[0][0] == "delta" and events[-1][0] == "done"  # step — только по-казахски
    step = (await _turn(portal, "/lesson/question", {}, QUESTION))[0][1]
    assert (step["article_label"], step["language"], step["untranslated"]) == (
        "Статья 1",
        "ru",
        False,
    )


async def test_flag_under_kazakh_text_is_counted_apart(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """«Неточность в статье» под переводом: менеджер видит, что ошибка может быть только в нём."""
    await _kazakh_hotel(portal_hotel)
    for name, language in (("Айгерим", "kk"), ("Дана", "kk"), ("Анна", None)):
        portal.client.cookies.clear()
        await _login(portal.client, portal_hotel, StaffRole.STAFF, name=name)
        extra = {} if language is None else {"language": language}
        for number in ("1", "2"):
            body = {"article_number": number, "flagged": True, **extra}
            assert (await _post(portal.client, "/flags", body)).json() == {"flagged": True}
    bad = {"article_number": "1", "flagged": True, "language": "en"}
    assert (await _post(portal.client, "/flags", bad)).status_code == 422
    portal.client.cookies.clear()
    await submit_login(portal.client, portal_hotel.login)
    page = await _page(portal, "/stats")
    assert "1 сотрудник · в казахском тексте — 2 сотрудника" in page


async def test_voice_is_silent_in_kazakh(portal: Portal, portal_hotel: PortalHotel) -> None:
    """Казахского голоса пока нет (PR 3): кнопок нет, а русский голос казахский текст не читает."""
    await _kazakh_hotel(portal_hotel)
    await _configure(portal_hotel.tenant_id, mentor_voice_enabled=True)
    login = unique_login()
    await create_staff_user(
        login,
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        ai_consents=(AiRecipient.OPENAI, AiRecipient.VOICE),
    )
    await submit_login(portal.client, login)
    assert "mentor-voice-state" in await _page(portal, "/quiz")
    await _choose(portal, "kk")
    for tab in ("/quiz", "/codex"):
        assert "mentor-voice-state" not in await _page(portal, tab), tab

    async def spoken(target: str) -> tuple[int, str]:
        response = await _post(portal.client, "/voice/speak", {"target": target})
        return response.status_code, response.json()["error"]["code"]

    *_, (_, done) = await _turn(portal, "/quiz/new", {}, SURAQ)
    assert done["approved"] is False
    assert await spoken("question") == (409, "ERR-MENTOR-008")
    await _choose(portal, "ru")  # казахский вопрос открыт, а язык уже русский
    match = re.search(r'id="mentor-voice-state">(.*?)</script>', await _page(portal, "/quiz"), re.S)
    assert match is not None and json.loads(match.group(1))["shown"] is None
    await _turn(portal, "/quiz/answer", {"message": "Жауап"}, QATE)
    assert await spoken("verdict") == (409, "ERR-MENTOR-008")


@pytest.mark.parametrize(
    "words", [mentor_words.QUIZ, mentor_words.LESSON, mentor_words.FLAG, mentor_words.ERRORS]
)
def test_both_languages_have_the_same_words(words: mentor_words.Words) -> None:
    """Ключи и подстановки двух языков совпадают: пропавшая строка вышла бы пустой кнопкой."""

    def fields(text: str) -> set[str]:
        return {name for _, name, _, _ in string.Formatter().parse(text) if name}

    assert words[RU].keys() == words[KK].keys() and mentor_words.SWITCH[RU].keys() == (
        mentor_words.SWITCH[KK].keys()
    )
    for key, russian in words[RU].items():
        assert fields(russian) == fields(words[KK][key]), key
        assert not KAZAKH.search(russian), key


def test_lesson_words_after_a_number() -> None:
    assert [mentor_words.questions(n) for n in (1, 2, 5)] == ["1 вопрос", "2 вопроса", "5 вопросов"]
    assert mentor_words.questions(3, KK) == "3 сұрақ"
    assert mentor_words.questions_left(1, KK) == "1 сұрақ қалды"
    assert mentor_words.lesson_minutes(1, KK) == "шамамен бір минут"
