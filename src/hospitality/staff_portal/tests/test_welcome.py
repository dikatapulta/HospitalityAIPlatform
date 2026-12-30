"""Welcome-тренинг в кабинете (spec 0118 §5, §11; #1886): режим новичка, экраны, действия.

Курс и фото — выдуманные (`modules/mentor/tests/welcome_data.py`), моделей здесь нет. Сам ход
курса проверяют тесты модуля, скрипты страниц — `tests/browser/test_welcome.py`.
"""

from __future__ import annotations

import html
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.welcome_data import COURSE, upload
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_invites import create_invite
from hospitality.platform.totp import code_at, time_step
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import welcome, welcome_words
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

HOME = f"/staff/{HOTEL_SLUG}"
PAGE = f"{HOME}/welcome"
API = f"{HOME}/api/welcome"
NOW = f"{PAGE}/now"
JSON = {"origin": "https://test"}
WORDS = welcome_words.WORDS[welcome_words.RU]
EVER = datetime(2020, 1, 1, tzinfo=UTC)

pytestmark = pytest.mark.usefixtures("fake_file_storage")


async def _configure(tenant_id: uuid.UUID, **fields: Any) -> None:
    values: dict[str, Any] = {"mentor_welcome_enabled": True, **fields}
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                **values,
            ),
        )


async def _hotel(
    hotel: PortalHotel, *, text: str = COURSE, since: datetime | None = EVER, **fields: Any
) -> None:
    """Раздел включён, курс загружен; `since` — «Показывать новым с …»."""
    await _configure(hotel.tenant_id, **fields)
    with tenant_context(hotel.tenant_id):
        await upload(text)
        await mentor_api.set_welcome_newcomers_since(since)


async def _staff(
    client: AsyncClient,
    hotel: PortalHotel,
    *services: str,
    role: StaffRole = StaffRole.STAFF,
) -> tuple[uuid.UUID, httpx.Response]:
    """Завести сотрудника и войти; ответ — самого входа."""
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=hotel.tenant_id, role=role, service_keys=services
    )
    return user_id, await submit_login(client, login)


async def _post(client: AsyncClient, path: str, body: dict[str, Any] | None = None) -> Any:
    response = await client.post(f"{API}{path}", json=body or {}, headers=JSON)
    assert response.status_code == 200, response.text
    return response.json()


async def _page(client: AsyncClient, path: str = "") -> str:
    response = await client.get(f"{PAGE}{path}")
    assert response.status_code == 200, (response.status_code, response.headers.get("location"))
    return html.unescape(response.text)


async def _finish(client: AsyncClient, *keys: str) -> str:
    """Пройти шаги так, как их проходит страница; вернуть, куда она уходит с последнего."""
    href = ""
    for key in keys:
        digest = re.search(r'data-digest="([0-9a-f]{64})"', await _page(client, f"/steps/{key}"))
        assert digest is not None
        href = (await _post(client, f"/steps/{key}/finish", {"digest": digest.group(1)}))["href"]
    return href


async def _answers(client: AsyncClient, *choices: int) -> dict[str, Any]:
    test = await _post(client, "/test")
    for choice in choices:
        body = {"attempt_id": test["attempt_id"], "turn": test["turn"], "choice": choice}
        test = (await _post(client, "/test/answer", body))["test"]
    return dict(test)


# ---------------------------------------------------------------------------
# Режим новичка
# ---------------------------------------------------------------------------


async def test_newcomer_enters_the_training_until_it_is_passed(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Вход — на свой шаг, «Обзор» — с карточкой первой; прошёл — режим выключился сам."""
    await _hotel(portal_hotel)
    _, entered = await _staff(client, portal_hotel, "hall")
    assert (entered.status_code, entered.headers["location"]) == (303, NOW)
    assert (await client.get(NOW)).headers["location"] == f"{PAGE}/start"
    home = html.unescape((await client.get(HOME)).text)
    assert "Начать обучение · 2 шага" in home
    # Карточка — раньше сводки смены, а «Новая заявка» и меню на месте.
    assert home.index("data-welcome-card") < home.index('aria-label="Сводка смены"')
    assert f'href="{HOME}/requests/new"' in home

    await _page(client, "/start")
    assert (await client.get(NOW)).headers["location"] == f"{PAGE}/steps/hotel"
    assert await _finish(client, "hotel") == f"{PAGE}/steps/hall"
    assert "Продолжить обучение · шаг\u00a02\u00a0из\u00a02" in (await client.get(HOME)).text
    for door in ("/staff/", f"{HOME}/login"):  # иконка на телефоне и открытый заново вход
        assert (await client.get(door)).headers["location"] == NOW

    assert await _finish(client, "hall") == f"{PAGE}/test"
    assert (await client.get(NOW)).headers["location"] == f"{PAGE}/test"
    assert "осталась проверка" in (await client.get(HOME)).text
    assert (await _answers(client, 0, 1))["passed"] is True

    assert (await client.get("/staff/")).headers["location"] == HOME
    assert (await client.get(NOW)).headers["location"] == PAGE
    assert "data-welcome-card" not in (await client.get(HOME)).text
    assert WORDS["passed"] in await _page(client)


async def test_link_from_a_notification_is_not_taken_over(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Рабочее важнее обучения: заявка и записка по ссылке открываются сами."""
    await _hotel(portal_hotel, memos_enabled=True)
    _, entered = await _staff(client, portal_hotel, "hall")
    assert entered.headers["location"] == NOW
    for path in ("/requests", "/requests/new", "/memos"):
        assert (await client.get(f"{HOME}{path}")).status_code == 200


async def test_training_does_not_catch_anyone_else(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Работающим годами, снятому менеджером и оператору платформы вход — как раньше."""
    await _hotel(portal_hotel, since=datetime.now(UTC) + timedelta(days=1))
    veteran, entered = await _staff(client, portal_hotel, "hall")
    assert entered.headers["location"] == HOME
    assert "data-welcome-card" not in (await client.get(HOME)).text
    assert (await client.get(PAGE)).status_code == 200  # а сам раздел открыт всегда

    with tenant_context(portal_hotel.tenant_id):
        for assigned, landing in ((True, NOW), (False, HOME)):
            await mentor_api.assign_welcome(
                [veteran], assigned=assigned, actor_user_id=portal_hotel.user_id
            )
            assert (await client.get("/staff/")).headers["location"] == landing
        await mentor_api.set_welcome_newcomers_since(EVER)
    login = unique_login()
    _, secret = await create_superadmin(portal_hotel.tenant_id, login)
    code = code_at(secret, time_step(utc_now()))
    entered = await second_client.post(
        f"{HOME}/superadmin", data={"login": login.lower(), "password": PASSWORD, "code": code}
    )
    assert (entered.status_code, entered.headers["location"]) == (303, f"{HOME}/team")
    assert (await second_client.get("/staff/")).headers["location"] == HOME


async def test_accepted_invite_leads_to_the_training(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Первый вход новичка — по приглашению; без тренинга — в очередь, как раньше."""
    await _hotel(portal_hotel)
    for browser, landing in ((client, NOW), (second_client, f"{HOME}/requests")):
        grant = await create_invite(
            portal_hotel.tenant_id,
            StaffRole.STAFF,
            "Новичок",
            unique_login(),
            invited_by=portal_hotel.user_id,
        )
        path = f"/staff/invite/{grant.invite_token}"
        accepted = await browser.post(path, data={"password": PASSWORD})
        assert (accepted.status_code, accepted.headers["location"]) == (303, landing)
        await _configure(portal_hotel.tenant_id, mentor_welcome_enabled=False)


async def test_section_off_or_outside_the_hotel_set_is_closed(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    _, entered = await _staff(client, portal_hotel, "hall")
    assert entered.headers["location"] == NOW
    for fields in ({"mentor_welcome_enabled": False}, {"cabinet_sections": ("memos",)}):
        await _configure(portal_hotel.tenant_id, **fields)
        assert (await client.get("/staff/")).headers["location"] == HOME
        for path in ("", "/now", "/start", "/steps/hotel", "/test", "/week"):
            assert (await client.get(f"{PAGE}{path}")).status_code == 404, path
        closed = await client.post(f"{API}/test", json={}, headers=JSON)
        assert closed.status_code == 404
        home = (await client.get(HOME)).text
        assert "data-welcome-card" not in home and f'href="{PAGE}"' not in home


async def test_training_is_a_tab_of_mentor_or_an_item_of_the_menu(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Есть «Наставник» — тренинг внутри него; нет — свой пункт: ключ модели ему не нужен."""
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")

    def menu(page: str) -> str:
        return page[page.index('<aside class="app-side"') : page.index("</aside>")]

    page = await _page(client)
    assert f'href="{PAGE}" aria-current="page"' in menu(page)
    assert WORDS["ask_mentor"] not in page
    await _configure(portal_hotel.tenant_id, mentor_enabled=True)
    page = await _page(client)
    assert f'href="{PAGE}"' not in menu(page)
    assert f'href="{HOME}/mentor" aria-current="page"' in menu(page)
    assert WORDS["ask_mentor"] in page and WORDS["ask_mentor"] in await _page(
        client, "/steps/hotel"
    )
    tabs = (await client.get(f"{HOME}/mentor")).text
    assert f'<a class="tab" href="{PAGE}">{welcome.NAV_TITLE}</a>' in tabs


# ---------------------------------------------------------------------------
# Экраны и действия
# ---------------------------------------------------------------------------


async def test_course_is_not_uploaded_yet(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await _configure(portal_hotel.tenant_id)
    _, entered = await _staff(client, portal_hotel)
    assert entered.headers["location"] == HOME
    assert WORDS["missing"] in await _page(client)
    for path in ("/now", "/start", "/steps/hotel", "/test", "/week"):
        assert (await client.get(f"{PAGE}{path}")).headers["location"] == PAGE, path


async def test_start_asks_the_job_and_the_place(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    text = COURSE.replace("Дорожка: Зал | Ресторан", "Дорожка: Зал | | lobby.png").replace(
        "Дорожка: Кухня | Кухня", "Дорожка: Кухня\nМесто: Веранда\nПриветствие: Рады вам."
    )
    await _hotel(portal_hotel, text=text)
    await _staff(client, portal_hotel, "hall")
    page = await _page(client, "/start")
    assert "Рады вам." in page and WORDS["job_question"] in page
    assert WORDS["place_other"] in page and " checked" not in page
    assert page.count(f'src="{PAGE}/photos/') == 1

    href = (await _post(client, "/tracks", {"tracks": ["Зал", "Веранда"]}))["href"]
    assert href == f"{PAGE}/steps/hotel"
    page = await _page(client, "/start")
    assert re.findall(r'value="([^"]*)" checked', page) == ["Зал", "Веранда"]
    assert "Зал · Веранда" in await _page(client)

    await _post(client, "/tracks", {"tracks": []})  # «Другая работа»
    assert re.findall(r'value="([^"]*)" checked', await _page(client, "/start")) == ["", ""]
    assert WORDS["track_none"] in await _page(client)
    refused = await client.post(f"{API}/tracks", json={"tracks": ["Бар"]}, headers=JSON)
    assert refused.json()["error"]["code"] == "ERR-MENTOR-013"


async def test_step_shows_uploaded_text_as_text(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Архив чужой разметки не приносит: теги и адреса остаются буквами (§3)."""
    hostile = '<img src=x onerror=alert(1)> <a href="https://evil.example">жми</a>'
    await _hotel(portal_hotel, text=COURSE.replace("Ещё текст.", hostile))
    await _staff(client, portal_hotel, "hall")
    raw = (await client.get(f"{PAGE}/steps/hotel")).text
    assert "<img src=x" not in raw and 'href="https://evil.example"' not in raw
    assert hostile in html.unescape(raw)
    assert 'aria-label="Шаг 1 из 2"' in raw
    # Кнопка внизу названа следующим шагом, а не «Далее».
    assert re.search(r"data-welcome-next><span>Зал</span>", raw)


async def test_newcomer_returns_to_the_same_card(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    digest = re.search(r'data-digest="(\w+)"', await _page(client, "/steps/hotel"))
    assert digest is not None
    await _post(client, "/steps/hotel/card", {"card": 1, "digest": digest.group(1)})
    assert (await client.get(NOW)).headers["location"] == f"{PAGE}/steps/hotel#card-2"


async def test_last_step_leads_to_the_skipped_one(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    assert await _finish(client, "hall") == f"{PAGE}/steps/hotel"
    assert "Зал" in await _page(client, "/steps/hall")
    # Шага чужой дорожки нет: страница ведёт к списку, действие — 404.
    assert (await client.get(f"{PAGE}/steps/kitchen")).headers["location"] == PAGE
    body = {"digest": "0" * 64}
    foreign = await client.post(f"{API}/steps/kitchen/finish", json=body, headers=JSON)
    assert foreign.status_code == 404


async def test_check_hides_the_answer_and_sends_back_to_the_step(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel, mentor_welcome_pass_percent=100)
    await _staff(client, portal_hotel, "hall")
    assert WORDS["test_closed"] in await _page(client, "/test")
    assert (await client.post(f"{API}/test", json={}, headers=JSON)).status_code == 409
    await _finish(client, "hotel", "hall")
    page = await _page(client, "/test")
    assert "2 вопроса" in page and "100\u00a0%" in page
    assert "нужно переодеться" not in page

    test = await _post(client, "/test")
    assert set(test["question"]) == {"text", "options"}
    body = {"attempt_id": test["attempt_id"], "turn": 0, "choice": 1}
    answer = await _post(client, "/test/answer", body)
    assert (answer["correct"], answer["correct_option"]) == (False, 0)
    assert answer["explanation"] == "нужно переодеться."
    assert await _post(client, "/test/answer", body) == answer  # разбор потерялся — тот же
    failed = await _answers(client, 1)
    assert (failed["percent"], failed["passed"]) == (50, False)
    assert [step["key"] for step in failed["review_steps"]] == ["hotel"]
    assert "Не сдано, 50\u00a0%" in await _page(client)
    assert (await _answers(client, 0, 1))["passed"] is True  # пересдача — сразу


async def test_first_week_is_marked_by_the_newcomer(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    text = COURSE.replace("Ключ: uniform", "Ключ: uniform\nДень: 1")
    await _hotel(portal_hotel, text=text)
    user_id, _ = await _staff(client, portal_hotel, "hall")
    page = await _page(client, "/week")
    assert page.index("День 1") < page.index("Получил форму") < page.index(WORDS["any_day"])
    await _post(client, "/tasks/uniform", {"done": True})
    assert WORDS["waiting"] in await _page(client, "/week")
    assert "Отмечено 1 из 2" in await _page(client)

    learner = mentor_api.WelcomeLearner(
        user_id=user_id, service_keys=frozenset({"hall"}), joined_at=EVER
    )
    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.confirm_welcome_task(
            learner, "uniform", confirmed=True, actor_user_id=portal_hotel.user_id
        )
    page = await _page(client, "/week")
    assert WORDS["confirmed"] in page and page.count("data-task-done=") == 1
    undo = await client.post(f"{API}/tasks/uniform", json={"done": False}, headers=JSON)
    assert undo.status_code == 409  # подтверждённое новичок не снимает


async def test_photos_only_of_the_course_and_only_after_login(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    page = await _page(client, "/steps/hall")
    links = re.findall(rf'src="({PAGE}/photos/[0-9a-f-]+)"', page)
    assert len(links) == 2  # портрет и столовая; у второго человека — силуэт
    photo = await client.get(links[0])
    assert (photo.status_code, photo.headers["content-type"]) == (200, "image/webp")
    assert (await second_client.get(links[0])).status_code == 303
    assert (await client.get(f"{PAGE}/photos/{uuid.uuid4()}")).status_code == 404


async def test_actions_need_the_page_of_the_same_site(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    paths = {
        "/tracks": {"tracks": []},
        "/steps/hotel/card": {"card": 0, "digest": "0" * 64},
        "/steps/hotel/finish": {"digest": "0" * 64},
        "/test": {},
        "/test/answer": {"attempt_id": str(uuid.uuid4()), "turn": 0, "choice": 0},
        "/tasks/uniform": {"done": True},
        "/language": {"language": "kk"},
    }
    for path, body in paths.items():
        foreign = await client.post(
            f"{API}{path}", json=body, headers={"origin": "https://evil.example"}
        )
        assert foreign.status_code == 403, path


async def test_kazakh_step_is_offered_after_the_check(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Проверен один шаг: он — по-казахски, остальные — по-русски с пометкой (§8)."""
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    assert "data-language=" not in await _page(client)
    # Казахский выбран в «Наставнике», а в курсе перевода нет: пометка — и путь обратно.
    await _post(client, "/language", {"language": "kk"})
    assert welcome_words.WORDS[welcome_words.KK]["in_russian"] in await _page(
        client, "/steps/hotel"
    )
    assert 'data-language="ru"' in await _page(client)
    await _post(client, "/language", {"language": "ru"})
    with tenant_context(portal_hotel.tenant_id):
        unit = next(u for u in await mentor_api.welcome_translations() if u.unit == "hotel")
        assert unit.digest is not None
        await mentor_api.mark_welcome_translation(
            unit.unit,
            digest=unit.digest,
            checked_on=datetime.now(UTC).date(),
            checker_title="Переводчик",
            marked_by_user_id=portal_hotel.user_id,
        )
    assert 'data-language="kk"' in await _page(client)
    await _post(client, "/language", {"language": "kk"})
    kazakh = welcome_words.WORDS[welcome_words.KK]
    page = await _page(client, "/steps/hotel")
    assert "Қысқа мәтін." in page and kazakh["back"] in page
    assert kazakh["in_russian"] not in page
    page = await _page(client, "/steps/hall")
    assert kazakh["in_russian"] in page and "Анна Примерова" in page


def test_words_exist_in_both_languages() -> None:
    russian, kazakh = (welcome_words.WORDS[key] for key in (welcome_words.RU, welcome_words.KK))
    assert russian.keys() == kazakh.keys()
    for key, text in russian.items():
        places = set(re.findall(r"\{\w+\}", text))
        assert places == set(re.findall(r"\{\w+\}", kazakh[key])), key
    assert [key for key, text in kazakh.items() if not text] == []


async def test_page_state_is_json(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    await _finish(client, "hotel", "hall")
    raw = (await client.get(f"{PAGE}/test")).text
    state = re.search(r'id="welcome-test-state">(.*?)</script>', raw, re.S)
    assert state is not None
    assert json.loads(state.group(1))["api"] == f"{API}/test"
