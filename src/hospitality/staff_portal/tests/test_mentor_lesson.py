"""«Урок дня» в кабинете (spec 0114 §6–7, #1617): строка над вкладками, экран, ход урока.

Модель — Fake-адаптеры (`ai/mentor/tests/conftest.py::providers`): ни одного платного вызова.
Помощники и фикстуры — из `test_mentor.py` и `test_mentor_assign.py`. Скрипт экрана проверяет
`tests/browser/test_mentor_lesson.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import html
import json
import re
import uuid
from datetime import timedelta
from typing import Any

import pytest

from hospitality.ai.mentor.tests.conftest import LONG, codex_files, providers
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.models import AiRecipient, StaffRole
from hospitality.platform.staff_team import set_member_ai_consents
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import mentor_lesson, mentor_words
from hospitality.staff_portal.tests.conftest import PortalHotel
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
from hospitality.staff_portal.tests.test_mentor_assign import (
    _as_manager,
    _categories,
    _employee,
)

ASSIGN = "/lesson/assignments"
WORDS = mentor_words.LESSON[mentor_words.RU]
QUESTION = "Гость подходит, пока вы говорите по телефону. Что вы сделаете?"
RULE_CODEX = f"""Название: Кодекс отеля «Тест»
# Служба приёма
## Раздел 1. Стойка
### Глава 1. Администратор
Утверждена: 01.12.2026, управляющий
#### Статья 1. Встреча гостя
1. Встреча. {LONG}
Источник: стандарт службы приёма.
#### Статья 2. Жалоба гостя
1. Жалоба. {LONG}
Источник: стандарт службы приёма.
### Глава 2. Консьерж
#### Статья 3. Такси
1. Такси. {LONG}
Источник: проба.
"""


async def _upload(tenant_id: uuid.UUID, text: str = RULE_CODEX) -> None:
    with tenant_context(tenant_id):
        await mentor_api.replace_codex(
            codex_files(text), embeddings=None, embedding_model=None, uploaded_by_user_id=None
        )


async def _switch(tenant_id: uuid.UUID, on: bool) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            tenant_id,
            lambda config: config.model_copy(update={"mentor_lesson_enabled": on}),
        )


async def _lesson_hotel(hotel: PortalHotel) -> None:
    await _hotel(hotel.tenant_id, codex=False)
    await _switch(hotel.tenant_id, True)
    await _upload(hotel.tenant_id)


async def _consent(user_id: uuid.UUID, tenant_id: uuid.UUID, *, given: bool) -> None:
    """Отметка согласия на OpenAI в «Сотрудниках»: поставить или снять."""
    marks = [AiRecipient.OPENAI] if given else []
    with tenant_context(tenant_id):
        await set_member_ai_consents(user_id, tenant_id, marks, actor_user_id=user_id)


async def _assign(portal: Portal, hotel: PortalHotel, *services: str) -> str:
    await _as_manager(portal, hotel)
    body = {"chapters": [1], "service_keys": list(services) or None}
    created = await _post(portal.client, ASSIGN, body)
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


async def _turn(portal: Portal, path: str, body: dict[str, Any], answer: str) -> list[Any]:
    portal.answer_with(providers(answer=answer))
    response = await _post(portal.client, path, body)
    assert response.status_code == 200, response.text
    return _events(response.text)


async def _answer(portal: Portal, verdict: str) -> dict[str, Any]:
    await _turn(portal, "/lesson/question", {}, QUESTION)
    kind, done = (await _turn(portal, "/lesson/answer", {"message": "Улыбнусь."}, verdict))[-1]
    assert kind == "done", done
    return dict(done)


async def _page(portal: Portal, tab: str = "/lesson") -> str:
    response = await portal.client.get(f"{PAGE}{tab}")
    assert response.status_code == 200, response.text
    return html.unescape(response.text)


def _state(page: str) -> dict[str, Any]:
    match = re.search(r'id="mentor-lesson-state">(.*?)</script>', page, re.S)
    assert match is not None
    return dict(json.loads(match.group(1)))


async def test_switched_off_lesson_is_404_everywhere(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Флаг выключен (умолчание) — вкладок и строки нет, страницы и действия — 404."""
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _switch(portal_hotel.tenant_id, False)
    page = await _page(portal, "")
    assert mentor_lesson.TAB_TITLE not in page and "Итоги уроков" not in page
    for tab in ("lesson", "lessons"):
        assert (await portal.client.get(f"{PAGE}/{tab}")).status_code == 404
    calls: list[tuple[str, dict[str, Any]]] = [
        ("/lesson/question", {}),
        ("/lesson/answer", {"message": "Ответ"}),
        (ASSIGN, {"chapters": [1], "service_keys": None}),
        (f"{ASSIGN}/{uuid.uuid4()}/archive", {}),
    ]
    for path, body in calls:
        assert (await _post(portal.client, path, body)).status_code == 404, path


async def test_banner_leads_to_the_lesson_until_it_is_passed(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Строка — на страницах раздела у тех, кому урок назначен; пройден — строки нет."""
    await _lesson_hotel(portal_hotel)
    await _categories(portal_hotel.tenant_id)
    await _assign(portal, portal_hotel, "reception")

    await _employee(portal, portal_hotel, "housekeeping")
    assert "Урок дня —" not in await _page(portal, "")
    assert WORDS["not_assigned"] in await _page(portal)

    await _employee(portal, portal_hotel, "reception")
    for tab in ("", "/quiz", "/codex"):
        page = await _page(portal, tab)
        assert "Урок дня — 2 вопроса, около двух минут" in page, tab
        assert f'<a href="{PAGE}/lesson">Начать</a>' in page, tab
    assert "Урок дня — 2 вопроса" not in await _page(portal)  # на самом уроке она лишняя
    await _answer(portal, "Оценка: верно\nВсё так.")
    page = await _page(portal, "")
    assert "Урок дня — остался 1 вопрос" in page and ">Продолжить</a>" in page
    assert (await _answer(portal, "Оценка: неверно\nНет."))["completed"] is True
    assert "Урок дня —" not in await _page(portal, "")
    page = await _page(portal)
    assert f'role="status">{WORDS["finished"]}</p>' in page
    assert _state(page)["waiting"] is False


async def test_rule_on_the_screen_is_the_article_itself(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """`step` несёт тело статьи, а не текст модели; открытый вопрос переживает обновление."""
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _employee(portal, portal_hotel)
    with tenant_context(portal_hotel.tenant_id):
        [article] = (await mentor_api.get_articles(["1"])).values()

    events = await _turn(portal, "/lesson/question", {}, QUESTION)
    assert [kind for kind, _ in events][0] == "step" and events[-1][0] == "done"
    step = events[0][1]
    assert step == {
        "number": 1,
        "total": 2,
        "article_number": "1",
        "article_label": "Статья 1",
        "article_title": "Встреча гостя",
        "rule": {"text": article.body, "source": article.source},
        "language": "ru",
        "untranslated": False,
    }
    page = await _page(portal)
    assert _state(page)["step"] == step
    assert 'data-quiz-open="true"' in page and QUESTION in page


async def test_lesson_grades_stay_out_of_quiz_statistics(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _answer(portal, "Оценка: неверно\nНет.")  # менеджеру назначено «всем» — и ему
    assert "Пока никто не отвечал в «Тренировке»" in await _page(portal, "/stats")


async def test_reset_erases_the_dialog_and_keeps_the_lesson(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Обещание уведомления работника: «Начать заново» стирает переписку сразу — и урока;
    отвеченное остаётся отвеченным."""
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _employee(portal, portal_hotel)
    await _answer(portal, "Оценка: верно\nВсё так.")
    assert "Улыбнусь." in await _page(portal)
    reset = await _post(portal.client, "/reset", {"mode": "lesson"})
    assert reset.json() == {"deleted": True}
    page = await _page(portal)
    assert "Улыбнусь." not in page and QUESTION not in page
    assert '<button type="button" id="lesson-start" class="btn btn-primary">Продолжить' in page
    events = await _turn(portal, "/lesson/question", {}, QUESTION)
    assert (events[0][1]["number"], events[0][1]["article_number"]) == (2, "2")


async def test_past_lessons_do_not_name_articles_of_another_edition(
    portal: Portal, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Прошлые уроки свёрнуты; под разбором старше редакции статьи нет — номер уже у другой."""
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _employee(portal, portal_hotel)
    await _answer(portal, "Оценка: верно\nВсё так.")
    source = f'href="{PAGE}/codex#st-1"><b>Статья 1</b> Встреча гостя</a>'
    page = await _page(portal)
    assert source in page and WORDS["past_title"] not in page
    tomorrow = utc_now() + timedelta(days=1)
    monkeypatch.setattr(mentor_lesson, "utc_now", lambda: tomorrow)
    page = await _page(portal)
    assert source in page.split('class="card mentor-past"')[1].split("</details>")[0]

    renumbered = RULE_CODEX.replace("Статья 1. Встреча гостя", "Статья 1. Улыбка")
    await _upload(portal_hotel.tenant_id, renumbered)
    page = await _page(portal)
    assert "Улыбнусь." in page and "<b>Статья 1</b>" not in page


async def test_finished_lesson_answers_with_its_own_text(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Ответ без вопроса — текст урока, а не «нажмите „Новый вопрос“» «Тренировки»."""
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _employee(portal, portal_hotel)
    [(kind, error)] = await _turn(portal, "/lesson/answer", {"message": "Ответ"}, "Оценка: верно")
    assert (kind, error["code"]) == ("error", "ERR-MENTOR-003")
    assert error["message"] == mentor_words.ERRORS[mentor_words.RU]["lesson_closed"]


async def test_lesson_is_closed_without_consent_and_shielded(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Ход — под отметкой согласия «Наставника» и щитом CSRF."""
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    no_origin = await portal.client.post(f"{API}/lesson/question", json={})
    assert no_origin.status_code == 403
    user_id = await _login(portal.client, portal_hotel, StaffRole.STAFF)
    await _consent(user_id, portal_hotel.tenant_id, given=False)
    refused = await _post(portal.client, "/lesson/question", {})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ERR-AUTH-003")
