"""Экраны менеджера и старшего Welcome-тренинга (spec 0118 §13; #1886): права, действия, тексты.

Курс, люди и фото — выдуманные (`modules/mentor/tests/welcome_data.py`). Правила курса проверяют
тесты модуля, скрипт страниц — `tests/browser/test_welcome_manage.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import html
import re
import uuid
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import text, update

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.welcome_data import COURSE, PHOTOS, archive, photo
from hospitality.platform.models import MembershipStatus, StaffRole, Tenant, TenantMembership
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import welcome_manage, welcome_manage_api, welcome_manage_course
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel
from hospitality.staff_portal.tests.test_welcome import EVER, _configure, _hotel, _staff
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import create_staff_user, unique_login

PAGE = f"/staff/{HOTEL_SLUG}/welcome"
MANAGE = f"{PAGE}/manage"
API = f"/staff/{HOTEL_SLUG}/api/welcome/manage"
JSON = {"origin": "https://test"}
TABS = ("", "/week", "/course", "/people", "/translation")
# Служб у тестового отеля нет, а загрузка сверяет их с курсом: дорожки — без служб.
PLAIN = COURSE.replace("Зал | Ресторан", "Зал").replace("Кухня | Кухня", "Кухня")

pytestmark = pytest.mark.usefixtures("fake_file_storage")


async def _manager(client: AsyncClient, hotel: PortalHotel) -> uuid.UUID:
    user_id, _ = await _staff(client, hotel, role=StaffRole.MANAGER)
    return user_id


async def _person(hotel: PortalHotel, *services: str, role: StaffRole = StaffRole.STAFF) -> Any:
    """Сотрудник без входа — глазами модуля."""
    user_id = await create_staff_user(
        unique_login(), tenant_id=hotel.tenant_id, role=role, service_keys=services
    )
    return mentor_api.WelcomeLearner(
        user_id=user_id, service_keys=frozenset(services), joined_at=datetime.now(UTC)
    )


async def _page(client: AsyncClient, tail: str = "") -> str:
    response = await client.get(f"{MANAGE}{tail}")
    assert response.status_code == 200, (tail, response.status_code)
    return html.unescape(response.text)


async def _post(client: AsyncClient, path: str, body: dict[str, Any], status: int = 200) -> Any:
    response = await client.post(f"{API}{path}", json=body, headers=JSON)
    assert response.status_code == status, response.text
    return response.json()


async def _upload(client: AsyncClient, data: bytes) -> httpx.Response:
    return await client.post(
        f"{API}/course", files={"archive": ("курс.zip", data, "application/zip")}, headers=JSON
    )


def _section(page: str, title: str, until: str) -> str:
    return page[page.index(title) : page.index(until)]


# ---------------------------------------------------------------------------
# Права
# ---------------------------------------------------------------------------


async def test_pages_and_actions_by_level(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Сотруднику — ничего, старшему — только дела первой недели, менеджеру — всё."""
    await _hotel(portal_hotel)
    learner = await _person(portal_hotel, "hall")
    clients = {
        StaffRole.STAFF: client,
        StaffRole.SENIOR: second_client,
    }
    for role, browser in clients.items():
        await _staff(browser, portal_hotel, "hall", role=role)
    for tail in TABS:
        assert (await client.get(f"{MANAGE}{tail}")).status_code == 403, tail
        expected = 200 if tail == "/week" else 403
        assert (await second_client.get(f"{MANAGE}{tail}")).status_code == expected, tail
    actions: dict[str, dict[str, Any]] = {
        "/assign": {"user_ids": [str(learner.user_id)], "assigned": True},
        "/since": {"since": None},
        f"/people/{uuid.uuid4()}/clear": {},
        "/translation": {"unit": "hotel", "pair_digest": "0" * 64, "checked": False},
    }
    for path, body in actions.items():
        for browser in clients.values():
            await _post(browser, path, body, 403)
    confirm = f"/tasks/{learner.user_id}/uniform"
    await _post(client, confirm, {"confirmed": True}, 403)
    await _post(second_client, confirm, {"confirmed": True}, 409)  # право есть, дело не отмечено
    for browser in clients.values():
        assert (await _upload(browser, archive({"course.md": COURSE, **PHOTOS}))).status_code == 403
        person = await browser.post(
            f"{API}/people/{uuid.uuid4()}", files={"photo": ("a.png", b"x")}, headers=JSON
        )
        assert person.status_code == 403
    # Вход на эти экраны — со списка шагов: сотруднику его нет, старшему — сразу дела.
    assert "/welcome/manage" not in (await client.get(PAGE)).text
    entry = (await second_client.get(PAGE)).text
    assert f'href="{MANAGE}/week"' in entry and f'href="{MANAGE}"' not in entry


async def test_section_off_or_outside_the_hotel_set_is_closed(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    for fields in ({"mentor_welcome_enabled": False}, {"cabinet_sections": ("memos",)}):
        await _configure(portal_hotel.tenant_id, **fields)
        for tail in TABS:
            assert (await client.get(f"{MANAGE}{tail}")).status_code == 404, tail
        await _post(client, "/since", {"since": None}, 404)
        assert (await _upload(client, b"x")).status_code == 404


async def test_actions_need_the_page_of_the_same_site(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    evil = {"origin": "https://evil.example"}
    bodies: dict[str, dict[str, Any]] = {
        "/assign": {"user_ids": [str(uuid.uuid4())], "assigned": True},
        "/since": {"since": None},
        f"/tasks/{uuid.uuid4()}/uniform": {"confirmed": True},
        f"/people/{uuid.uuid4()}/clear": {},
        "/translation": {"unit": "hotel", "pair_digest": "0" * 64, "checked": False},
    }
    for path, body in bodies.items():
        assert (await client.post(f"{API}{path}", json=body, headers=evil)).status_code == 403, path
    for path in ("/course", f"/people/{uuid.uuid4()}"):
        foreign = await client.post(f"{API}{path}", files={"f": ("a", b"x")}, headers=evil)
        assert foreign.status_code == 403, path


# ---------------------------------------------------------------------------
# Курс
# ---------------------------------------------------------------------------


async def test_manager_uploads_the_first_course(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Курса нет — каждая вкладка ведёт к загрузке; загружен — виден новичку сразу."""
    await _configure(portal_hotel.tenant_id)
    await _manager(client, portal_hotel)
    assert f'href="{MANAGE}"' in (await client.get(PAGE)).text
    for tail in ("", "/week", "/people", "/translation"):
        assert f'href="{MANAGE}/course">Загрузить курс</a>' in await _page(client, tail), tail

    files: dict[str, bytes | str] = {"курс/course.md": PLAIN, "курс/план.docx": "x", **PHOTOS}
    response = await _upload(client, archive(files))
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["edition"], body["step_count"], body["question_count"]) == (1, 3, 3)
    assert body["unused_files"] == ["курс/план.docx"]
    page = await _page(client, "/course")
    assert "Добро пожаловать в «Пример»" in page and "Редакция 1" in page
    assert "Зал · карточек: 2 · вопросов: 1" in page and "сдано — от 80\u00a0%" in page
    assert "Куда вы пришли" in (await client.get(PAGE)).text


async def test_refused_archive_names_the_file_and_the_line(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    broken = await _upload(client, archive({"course.md": PLAIN.replace("Ключ: hall\n", "")}))
    error = broken.json()["error"]
    assert (broken.status_code, error["code"]) == (422, "ERR-MENTOR-011")
    assert "Файл course.md, строка 28" in error["message"]
    empty = await client.post(f"{API}/course", files={"archive": ("", b"")}, headers=JSON)
    assert empty.status_code == 422
    monkeypatch.setattr(welcome_manage_api, "_COURSE_BODY_BYTES", 100)
    large = await _upload(client, archive({"course.md": COURSE}))
    assert (large.status_code, large.json()["error"]["code"]) == (413, "ERR-FILES-001")
    assert "больше 30 МБ" in large.json()["error"]["message"]
    assert "Редакция 1" in await _page(client, "/course")  # прежний курс работает


# ---------------------------------------------------------------------------
# «Новички»
# ---------------------------------------------------------------------------


async def test_newcomers_are_grouped_and_assigned(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel, since=None)
    await _manager(client, portal_hotel)
    learner = await _person(portal_hotel, "hall")
    page = await _page(client)
    assert "Сейчас никто не проходит тренинг." in page
    assert f'name="user_ids" value="{learner.user_id}"' in page

    body: dict[str, Any] = {"user_ids": [str(learner.user_id)], "assigned": True}
    await _post(client, "/assign", body)
    going = _section(await _page(client), "Проходят", "Назначить тренинг")
    assert str(learner.user_id) in going and "Ещё не начат" in going
    assert "Первая неделя: отмечено 0 из 2" in going and "Видит шаги: <b>Зал</b>" in going
    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.open_welcome(learner)
        await mentor_api.mark_welcome_task(learner, "uniform", done=True)
    page = await _page(client)
    assert "Пройдено 0 из 2, сейчас — «Куда вы пришли»" in page
    assert f'href="{MANAGE}/week#learner-{learner.user_id}"' in page
    assert "Дел ждёт подтверждения: 1" in (await client.get(PAGE)).text

    # Дорожку новичка правит менеджер; такой нет в курсе — отказ, ничего не записано.
    await _post(client, "/assign", {**body, "tracks": ["Кухня"]})
    assert "Видит шаги: <b>Кухня</b>" in await _page(client)
    refused = await _post(client, "/assign", {**body, "tracks": ["Бар"]}, 409)
    assert refused["error"]["code"] == "ERR-MENTOR-013"
    assert "Видит шаги: <b>Кухня</b>" in await _page(client)
    await _post(client, "/assign", {**body, "assigned": False})
    assert "Сейчас никто не проходит тренинг." in await _page(client)


async def test_nobody_outside_the_hotel_is_assigned(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Прогресс ссылается на учётку, а не на членство: чужую и отключённую отсекает кабинет."""
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    async with platform_session_scope() as session:
        other_hotel = Tenant(slug="hotel-b", name="Hotel B")
        session.add(other_hotel)
        await session.flush()
        other_id = other_hotel.id
    stranger = await create_staff_user(unique_login(), tenant_id=other_id, role=StaffRole.STAFF)
    fired, mine = await _person(portal_hotel, "hall"), await _person(portal_hotel, "hall")
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == fired.user_id)
            .values(status=MembershipStatus.REVOKED)
        )
    for user_id in (stranger, fired.user_id):
        body = {"user_ids": [str(mine.user_id), str(user_id)], "assigned": True}
        assert (await _post(client, "/assign", body, 404))["error"]["code"] == "ERR-AUTH-008"
        await _post(client, f"/tasks/{user_id}/uniform", {"confirmed": True}, 404)
    with tenant_context(portal_hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(text("SELECT count(*) FROM mentor_welcome_learners")) == 0


async def test_since_is_the_start_of_the_hotel_day(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel, since=None)
    await _manager(client, portal_hotel)
    await _post(client, "/since", {"since": "2026-12-29"})
    with tenant_context(portal_hotel.tenant_id):
        course = await mentor_api.get_welcome_course()
    assert course is not None
    assert course.show_to_joined_since == datetime(2026, 12, 28, 19, 0, tzinfo=UTC)  # Алматы, UTC+5
    assert 'name="since" value="2026-12-29"' in await _page(client)
    await _post(client, "/since", {"since": None})
    assert 'name="since" value=""' in await _page(client)


def _summary(**values: Any) -> mentor_api.WelcomeLearnerSummary:
    base: dict[str, Any] = {
        "user_id": uuid.uuid4(),
        "due": True,
        "started_at": EVER,
        "tracks": (),
        "ask_track": False,
        "steps_done": 2,
        "step_count": 2,
        "current_step": None,
        "attempt_count": 0,
        "question_count": 2,
        "test_passed": False,
        "passed_at": None,
        "tasks": (),
    }
    return mentor_api.WelcomeLearnerSummary(**{**base, **values})


def test_progress_line_says_where_the_newcomer_is() -> None:
    lines = [
        welcome_manage.progress_line(_summary(**values), UTC)
        for values in (
            {"passed_at": datetime(2026, 12, 29, tzinfo=UTC)},
            {"started_at": None, "steps_done": 0},
            {"steps_done": 1, "current_step": "Зал", "test_passed": True},
            {"ask_track": True},
            {"attempt_count": 2},
            {},
            # Отметки «пройден» ещё нет: её ставит следующий вход сотрудника (#1928).
            {"attempt_count": 1, "test_passed": True},
            {"question_count": 0},
        )
    ]
    assert lines == [
        "Пройден 29.12.2026",
        "Ещё не начат",
        "Пройдено 1 из 2, сейчас — «Зал» · проверка сдана",
        "Шаги пройдены, осталось ответить, кем и где работает",
        "Шаги пройдены, проверка не сдана — 2 попытки",
        "Шаги пройдены, осталась проверка",
        "Всё пройдено, отметка «пройден» — при следующем входе",
        "Всё пройдено, отметка «пройден» — при следующем входе",
    ]


def test_unknown_place_is_named_even_after_the_answer() -> None:
    """Место новой редакции у ответившего раньше не спрашивается — его видит менеджер (§4)."""

    def track(name: str, *, place: bool = False) -> dict[str, Any]:
        return {"name": name, "place": place}

    def line(known: list[dict[str, Any]], **values: Any) -> tuple[str, str]:
        step = {"key": "a", "title": "А", "cards": []}
        course = mentor_api.WelcomeCourse.model_validate(
            {"title": "Т", "tracks": known, "steps": [step]}
        )
        return welcome_manage.tracks_line(course, _summary(**values))

    both = [track("Зал"), track("Веранда", place=True)]
    assert line([]) == ("", "")
    assert line(both, tracks=("Зал",)) == ("Зал", "Не указано: место работы")
    assert line(both, tracks=("Зал", "Веранда")) == ("Зал · Веранда", "")
    assert line(both, ask_track=True) == ("", "Не указано: кем работает, место работы")
    assert line(both) == ("Только общие шаги", "")  # «Другая работа» — тоже ответ
    assert line([track("Зал")], tracks=("Зал",)) == ("Зал", "")


# ---------------------------------------------------------------------------
# «Первая неделя»
# ---------------------------------------------------------------------------


async def test_senior_confirms_only_the_own_service(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    senior, _ = await _staff(client, portal_hotel, "hall", role=StaffRole.SENIOR)
    own, foreign = await _person(portal_hotel, "hall"), await _person(portal_hotel, "kitchen")
    myself = mentor_api.WelcomeLearner(
        user_id=senior, service_keys=frozenset({"hall"}), joined_at=datetime.now(UTC)
    )
    with tenant_context(portal_hotel.tenant_id):
        for learner in (own, foreign, myself):
            await mentor_api.mark_welcome_task(learner, "uniform", done=True)
    page = await _page(client, "/week")
    assert f'id="learner-{own.user_id}"' in page
    assert str(foreign.user_id) not in page and f'id="learner-{senior}"' not in page
    assert page.count('data-manage-confirm="true"') == 1
    assert "проверка" not in page.lower()  # итог проверки старшему не виден

    path = f"/tasks/{own.user_id}/uniform"
    await _post(client, f"/tasks/{foreign.user_id}/uniform", {"confirmed": True}, 404)
    await _post(client, f"/tasks/{senior}/uniform", {"confirmed": True}, 409)
    await _post(client, path, {"confirmed": True})
    page = await _page(client, "/week")
    assert "Подтверждено" in page and 'data-manage-confirm="false"' in page
    with tenant_context(portal_hotel.tenant_id):
        [summary] = await mentor_api.welcome_overview([own])
        assert summary.tasks[0].confirmed_by_user_id == senior
    await _post(client, path, {"confirmed": False})
    assert 'data-manage-confirm="true"' in await _page(client, "/week")


async def test_week_shows_the_waiting_first_and_the_finished_last(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel, since=None)
    manager = await _manager(client, portal_hotel)
    going, waiting, finished, visitor = [await _person(portal_hotel, "hall") for _ in range(4)]
    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.assign_welcome([going.user_id], assigned=True, actor_user_id=manager)
        await mentor_api.open_welcome(visitor)  # заглянул сам: дел не ждёт
        await mentor_api.mark_welcome_task(waiting, "uniform", done=True)
        for key in ("uniform", "hall-tour"):
            await mentor_api.mark_welcome_task(finished, key, done=True)
            await mentor_api.confirm_welcome_task(
                finished, key, confirmed=True, actor_user_id=manager
            )
    page = await _page(client, "/week")
    order = [page.index(f'id="learner-{who.user_id}"') for who in (waiting, going, finished)]
    assert order == sorted(order)
    assert order[1] < page.index("Всё подтверждено · 1") < order[2]
    assert str(visitor.user_id) not in page


# ---------------------------------------------------------------------------
# «Люди» и «Перевод»
# ---------------------------------------------------------------------------


async def test_manager_replaces_and_clears_a_person(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    page = await _page(client, "/people")
    ids = re.findall(r'data-manage-person="([0-9a-f-]+)"', page)
    assert len(ids) == 2 and "Анна Примерова" in page and "правили в кабинете" not in page

    async def edit(fields: dict[str, str], picture: bytes | None = None) -> httpx.Response:
        files: dict[str, Any] = {name: (None, value) for name, value in fields.items()}
        if picture is not None:
            files["photo"] = ("фамилия.png", picture, "image/png")
        return await client.post(f"{API}/people/{ids[0]}", files=files, headers=JSON)

    changed = await edit({"full_name": "Вера Новая"}, photo((3, 3, 3)))
    assert changed.status_code == 200, changed.text
    assert (changed.json()["full_name"], changed.json()["edited"]) == ("Вера Новая", True)
    portrait = changed.json()["photo_file_id"]
    assert portrait is not None
    page = await _page(client, "/people")
    assert "Вера Новая · правили в кабинете" in page and f"{PAGE}/photos/{portrait}" in page
    dropped = await edit({"full_name": "Вера Новая", "drop_photo": "1"})
    assert dropped.json()["photo_file_id"] is None
    assert (await edit({"full_name": "  "})).status_code == 422
    broken = await edit({"full_name": "Вера Новая"}, b"not a picture")
    assert broken.json()["error"]["code"] == "ERR-FILES-002"
    await _post(client, f"/people/{ids[0]}/clear", {})
    page = await _page(client, "/people")
    assert "Вера Новая" not in page and "Управляющий" in page
    await _post(client, f"/people/{uuid.uuid4()}/clear", {}, 404)


async def test_card_of_a_switched_off_account_is_flagged(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    gone = await create_staff_user(
        unique_login(),
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name="Примерова  АННА",
    )
    assert welcome_manage_course.ACCOUNT_OFF not in await _page(client, "/people")
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == gone)
            .values(status=MembershipStatus.REVOKED)
        )
    assert (await _page(client, "/people")).count(welcome_manage_course.ACCOUNT_OFF) == 1


async def test_translation_is_marked_by_the_sheet(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    page = await _page(client, "/translation")
    assert "Проверено 0 из 5, ждут проверки 2, переведены не целиком 3" in page
    assert "Қысқа мәтін." in page and "Верный ответ" in page
    pattern = r'class="tr-mark" data-article="([\w-]+)" data-digest="(\w{64})"'
    marks = dict(re.findall(pattern, page))
    assert set(marks) == {"hotel", "first-week"}
    body = {"unit": "hotel", "pair_digest": marks["hotel"], "checked": True}
    sheet = {"checked_on": "2026-12-01", "checker_title": " Переводчик "}
    for extra in ({}, {**sheet, "checker_title": " "}, {**sheet, "checked_on": "2999-01-01"}):
        await _post(client, "/translation", {**body, **extra}, 422)
    stale = {**body, **sheet, "pair_digest": "0" * 64}
    assert (await _post(client, "/translation", stale, 409))["error"]["code"] == "ERR-MENTOR-010"
    await _post(client, "/translation", {**body, **sheet})
    page = await _page(client, "/translation")
    assert "Перевод проверен 01.12.2026, Переводчик" in page and "Проверено 1 из 5" in page
    await _post(client, "/translation", {**body, "checked": False})
    assert "Проверено 0 из 5" in await _page(client, "/translation")


async def test_uploaded_text_stays_text_on_every_page(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    hostile = "<img src=x onerror=alert(1)>"
    course = COURSE.replace("Анна Примерова", hostile).replace("Короткий текст.", hostile)
    course = course.replace("Дело. Получил форму", f"Дело. {hostile}")
    course = course.replace("## Шаг. Куда вы пришли", f"## Шаг. {hostile}")
    await _hotel(portal_hotel, text=course)
    await _manager(client, portal_hotel)
    learner = await _person(portal_hotel, "hall")
    with tenant_context(portal_hotel.tenant_id):
        await mentor_api.open_welcome(learner)
    for tail in TABS:
        raw = (await client.get(f"{MANAGE}{tail}")).text
        assert "<img src=x" not in raw, tail
        assert hostile in html.unescape(raw), tail


async def test_pages_mark_the_menu_item(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel)
    await _manager(client, portal_hotel)
    for tail in TABS:
        page = (await client.get(f"{MANAGE}{tail}")).text
        assert f'href="{PAGE}" aria-current="page"' in page, tail
        current = f'href="{MANAGE}{tail}" aria-current="page"'
        assert current in page, tail


def test_since_moment_handles_no_date() -> None:
    assert welcome_manage.since_moment(None, UTC) is None
    assert welcome_manage.since_moment(date(2026, 1, 2), UTC) == datetime(2026, 1, 2, tzinfo=UTC)
