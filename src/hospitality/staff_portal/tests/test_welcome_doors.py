"""Двери кабинета и Welcome-тренинг (spec 0118 §5, #1928): адрес через вход, новый пароль, выбор
отеля, новая редакция посреди шага, строка «Обзора» старшему и менеджеру, начало по-казахски.

Курс — выдуманный (`modules/mentor/tests/welcome_data.py`); сам режим новичка —
`test_welcome.py`.
"""

from __future__ import annotations

import html
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.welcome_data import COURSE, KAZAKH_START, upload
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, UserIdentity
from hospitality.platform.staff_credentials import password_external_id
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import browser
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_welcome import (
    API,
    HOME,
    JSON,
    NOW,
    PAGE,
    WORDS,
    _finish,
    _hotel,
    _page,
    _post,
    _staff,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

pytestmark = pytest.mark.usefixtures("fake_file_storage")

LOGIN = f"{HOME}/login"
# Новая редакция: шаг `extra` появился — его нет в первом чтении курса, есть во втором.
WITH_EXTRA = COURSE.replace(
    "## Шаг. Зал", "## Шаг. Новый\nКлюч: extra\n### Карточка. Новое\nТекст.\n## Шаг. Зал", 1
)


# ---------------------------------------------------------------------------
# Адрес через вход
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        f"{HOME}",
        f"{HOME}/",
        f"{HOME}/requests/{uuid.UUID(int=7)}",
        f"{HOME}/memos?tab=mine&page=2",
        f"{HOME}/files/act-2026.pdf",
        f"{HOME}/requests?q=%D0%B0%D0%B1",
    ],
)
def test_own_page_of_the_hotel_is_kept(value: str) -> None:
    assert browser.safe_next(HOTEL_SLUG, value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "https://evil.example/staff/hotel-a",
        "//evil.example",
        f"//evil.example{HOME}",
        "\\\\evil.example",
        f"{HOME}\\..\\..\\evil",
        f"/\\evil.example{HOME}",
        f"{HOME}//evil.example",
        "javascript:alert(1)",
        f"javascript:{HOME}",
        "/staff/other-hotel/requests",
        f"{HOME}-other/requests",
        f"{HOME}/../other-hotel/requests",
        f"{HOME}/./requests",
        f"{HOME}/%2e%2e/other-hotel",
        f"{HOME}/%2F%2Fevil.example",
        f"{HOME}/requests%5c..",
        f"{HOME}/re quests",
        f"{HOME}/requests\n",
        f"{HOME}/requests?q=a b",
        f"{HOME}/заявки",
        f"{HOME}/login",
        f"{HOME}/login?next={HOME}/requests",
        f"{HOME}/api/requests",
        "/staff/",
        "/staff/login",
        f"{HOME}/{'a' * browser.MAX_NEXT_CHARS}",
    ],
)
def test_foreign_or_odd_address_is_dropped(value: str | None) -> None:
    """Вход — дверь: чужой сайт, другой отель, `//`, обратная косая черта, точки и `%` пути,
    сама форма входа и действия — отброшены."""
    assert browser.safe_next(HOTEL_SLUG, value) is None


def test_odd_hotel_from_the_path_is_dropped() -> None:
    assert browser.safe_next("..", "/staff/../evil") is None
    assert browser.safe_next(".", "/staff/./x") is None


async def test_expired_session_returns_to_the_page_after_login(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Ссылка из уведомления без сессии → вход → та же страница, а не «Обзор»."""
    target = f"{HOME}/requests?status=new"
    sent = await client.get(target)
    assert sent.status_code == 303
    location = urlsplit(sent.headers["location"])
    assert location.path == LOGIN and parse_qs(location.query) == {"next": [target]}
    form = html.unescape((await client.get(sent.headers["location"])).text)
    assert f'<input type="hidden" name="next" value="{target}">' in form
    entered = await client.post(
        LOGIN, data={"login": portal_hotel.login, "password": PASSWORD, "next": target}
    )
    assert (entered.status_code, entered.headers["location"]) == (303, target)
    # Сессия жива — вход по той же ссылке сразу отдаёт страницу.
    again = await client.get(f"{LOGIN}?next={HOME}/memos")
    assert again.headers["location"] == f"{HOME}/memos"


async def test_wrong_password_keeps_the_address_and_foreign_one_is_ignored(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    target = f"{HOME}/requests"
    failed = await client.post(
        LOGIN, data={"login": portal_hotel.login, "password": "x" * 12, "next": target}
    )
    assert f'name="next" value="{target}"' in failed.text
    form = (await client.get(f"{LOGIN}?next=//evil.example")).text
    assert 'name="next"' not in form
    entered = await client.post(
        LOGIN,
        data={"login": portal_hotel.login, "password": PASSWORD, "next": "/staff/other/requests"},
    )
    assert entered.headers["location"] == HOME
    # Действие без сессии — 401 конвертом, адреса ему не запоминают.
    assert "next=" not in (await client.get(f"{HOME}/api/requests")).headers.get("location", "")


async def test_link_after_login_wins_over_the_newcomer_mode(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Рабочее важнее обучения (§5): новичка ссылка ведёт на заявку, без неё — на его шаг."""
    await _hotel(portal_hotel)
    login = unique_login()
    await create_staff_user(
        login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, service_keys=("hall",)
    )
    target = f"{HOME}/requests"
    entered = await client.post(LOGIN, data={"login": login, "password": PASSWORD, "next": target})
    assert entered.headers["location"] == target
    assert (await client.get(LOGIN)).headers["location"] == NOW


# ---------------------------------------------------------------------------
# Новый пароль и выбор отеля
# ---------------------------------------------------------------------------


async def test_new_password_leads_a_newcomer_to_the_training(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    member_login = unique_login()
    member_id = await create_staff_user(
        member_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, service_keys=("hall",)
    )
    await submit_login(client, portal_hotel.login)
    issued = await client.post(
        f"{HOME}/api/team/members/{member_id}/password-reset",
        json={"password": PASSWORD},
        headers=JSON,
    )
    assert issued.status_code == 200, issued.text
    reset_path = urlsplit(issued.json()["reset_url"]).path
    saved = await second_client.post(reset_path, data={"password": "another-horse-battery-2026"})
    assert (saved.status_code, saved.headers["location"]) == (303, NOW)


async def test_hotel_choice_leads_a_newcomer_to_the_training(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«Сменить отель» при нескольких членствах — через вход отеля, а не мимо шага."""
    await _hotel(portal_hotel)
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, service_keys=("hall",)
    )
    async with platform_session_scope() as session:
        other = Tenant(slug=f"other-{uuid.uuid4().hex[:8]}", name="Hotel B")
        session.add(other)
        await session.flush()
        found = await session.scalar(
            select(UserIdentity.user_id).where(
                UserIdentity.external_id == password_external_id(portal_hotel.tenant_id, login)
            )
        )
        assert found == user_id
        session.add(TenantMembership(user_id=user_id, tenant_id=other.id, role_key=StaffRole.STAFF))
    await submit_login(client, login)
    choice = (await client.get("/staff/")).text
    assert f'href="{LOGIN}"' in choice
    assert (await client.get(LOGIN)).headers["location"] == NOW


# ---------------------------------------------------------------------------
# Новая редакция посреди шага
# ---------------------------------------------------------------------------


def _between(
    monkeypatch: pytest.MonkeyPatch, name: str, text: str
) -> Callable[..., Awaitable[Any]]:
    """Подменить чтение модуля: перед ним (`read_welcome_step`) или после (`finish_…`)
    загружается новая редакция — как менеджер, нажавший «Загрузить» в то же мгновение."""
    original = getattr(mentor_api, name)

    async def replaced(*args: Any, **kwargs: Any) -> Any:
        if name == "read_welcome_step":
            await upload(text)
            return await original(*args, **kwargs)
        await original(*args, **kwargs)
        await upload(text)
        return await mentor_api.read_welcome(args[0])

    monkeypatch.setattr(mentor_api, name, replaced)
    return original


async def test_step_that_came_with_a_new_edition_mid_page_is_the_list(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Курс прочитан старой редакцией, шаг — новой: «шага нет», список шагов, а не 500."""
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    await _page(client, "/start")
    _between(monkeypatch, "read_welcome_step", WITH_EXTRA)
    opened = await client.get(f"{PAGE}/steps/extra")
    assert (opened.status_code, opened.headers["location"]) == (303, PAGE)


async def test_step_gone_with_a_new_edition_on_finish_is_no_such_step(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Шаг записан пройденным, а новая редакция его убрала: 404 ERR-MENTOR-013 — страница
    скажет «Тренинг обновился» и откроет заново (`static/welcome.js`)."""
    await _hotel(portal_hotel, text=WITH_EXTRA)
    await _staff(client, portal_hotel, "hall")
    page = await _page(client, "/steps/extra")
    digest = re.search(r'data-digest="([0-9a-f]{64})"', page)
    assert digest is not None
    _between(monkeypatch, "finish_welcome_step", COURSE)
    finished = await client.post(
        f"{API}/steps/extra/finish", json={"digest": digest.group(1)}, headers=JSON
    )
    assert finished.status_code == 404
    assert finished.json()["error"]["code"] == mentor_api.ERR_MENTOR_WELCOME_UNAVAILABLE


async def test_step_page_says_the_course_changed_before_reload(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    for path in ("/start", "/steps/hotel", "/week"):
        assert f'data-changed="{WORDS["changed"]}"' in await _page(client, path)


# ---------------------------------------------------------------------------
# «Обзор» старшего и менеджера
# ---------------------------------------------------------------------------


async def test_waiting_first_week_task_is_a_line_on_the_overview(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    await _page(client)
    await submit_login(second_client, portal_hotel.login)
    assert "data-welcome-waiting" not in (await second_client.get(HOME)).text
    await _post(client, "/tasks/uniform", {"done": True})
    await _post(client, "/tasks/hall-tour", {"done": True})

    line = "Первая неделя новичков · ждёт подтверждения: 2"
    manager = html.unescape((await second_client.get(HOME)).text)
    assert line in manager and f'href="{PAGE}/manage/week"' in manager
    assert "data-welcome-waiting" not in (await client.get(HOME)).text  # сотруднику — нет
    senior = unique_login()
    await create_staff_user(
        senior, tenant_id=portal_hotel.tenant_id, role=StaffRole.SENIOR, service_keys=("hall",)
    )
    await submit_login(second_client, senior)
    assert line in html.unescape((await second_client.get(HOME)).text)
    other = unique_login()
    await create_staff_user(
        other, tenant_id=portal_hotel.tenant_id, role=StaffRole.SENIOR, service_keys=("kitchen",)
    )
    await submit_login(second_client, other)
    assert "data-welcome-waiting" not in (await second_client.get(HOME)).text


async def test_course_without_questions_is_not_waiting_for_a_check(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Шаги пройдены, а новая редакция убрала вопросы: на «Обзоре» — «всё пройдено»."""
    await _hotel(portal_hotel)
    await _staff(client, portal_hotel, "hall")
    await _page(client, "/start")
    await _finish(client, "hotel", "hall")
    assert "осталась проверка" in (await client.get(HOME)).text
    without = re.sub(
        r"### Тест\.[^#]*?Почему: [^\n]*\n(#### Қазақша\.[^#]*?Неге: [^\n]*\n)?", "", COURSE
    )
    assert "### Тест." not in without
    with tenant_context(portal_hotel.tenant_id):
        await upload(without)
    assert "всё пройдено" in (await client.get(HOME)).text


async def test_start_screen_is_kazakh_after_the_check(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel, text=KAZAKH_START)
    await _staff(client, portal_hotel)
    await _post(client, "/language", {"language": "kk"})
    assert "Ас үй" not in await _page(client, "/start")
    with tenant_context(portal_hotel.tenant_id):
        start = (await mentor_api.welcome_translations())[0]
        assert start.unit == mentor_api.START_UNIT and start.digest is not None
        await mentor_api.mark_welcome_translation(
            start.unit,
            digest=start.digest,
            checked_on=datetime.now(UTC).date(),
            checker_title="Переводчик",
            marked_by_user_id=portal_hotel.user_id,
        )
    page = await _page(client, "/start")
    assert "«Пример»-ге қош келдіңіз" in page and "Ең бастысы қысқаша." in page
    # Показ — по-казахски, а выбор уходит по-русски, как названо в курсе.
    assert '<input type="radio" name="job" value="Кухня">' in page and "<span>Ас үй</span>" in page
    chosen = await _post(client, "/tracks", {"tracks": ["Кухня"]})
    assert chosen["href"] == f"{PAGE}/steps/hotel"
    assert "Ас үй" in await _page(client)
