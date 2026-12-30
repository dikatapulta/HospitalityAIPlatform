"""Набор разделов отеля в кабинете (spec 0087, #1215): меню, главная, нижняя панель,
прямые адреса, сигнал и ссылки на закрытые разделы. Правила набора (что скрыть нельзя,
сохранение, команда) — `tests/test_cabinet_sections.py`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.routing import iter_route_contexts
from httpx import AsyncClient
from structlog.testing import capture_logs

from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_invites import create_invite
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import section_list, sections, shell
from hospitality.staff_portal.router import router
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_queue import _make_request, _post_action
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
SAME_ORIGIN = {"origin": "https://test"}
# Первый набор копии отеля (тело #1215): «Сотрудники» и «Обзор» открыты и без него.
PILOT_SET = ("handover", "memos", "ideas")
_ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def every_switch_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Собственные выключатели разделов включены — закрывает только набор. Функций,
    которые пишут работу в «Очередь», «АВР» и на доску, здесь нет: они её открывают."""
    for name in (
        "ENABLE_HANDOVER_MANUAL",
        "ENABLE_DEMO_LOST_FOUND",
        "ENABLE_HOUSEKEEPING_FLOORS",
        "ENABLE_STAFF_STATS",
        "ENABLE_MANAGER_REPORT",
        "ENABLE_STAFF_CONVERSATIONS",
    ):
        monkeypatch.setenv(name, "true")
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


@pytest.fixture
def guest_requests_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ENABLE_SERVICE_REQUESTS", "true")
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def _hotel(
    tenant_id: uuid.UUID, chosen: tuple[str, ...] | None = PILOT_SET, **fields: Any
) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
                ideas_enabled=True,
                mentor_enabled=True,
                cabinet_sections=chosen,
                **fields,
            ),
        )


async def _login_as(
    client: AsyncClient, hotel: PortalHotel, role: StaffRole, services: tuple[str, ...] = ()
) -> None:
    staff_login = unique_login()
    await create_staff_user(
        staff_login, tenant_id=hotel.tenant_id, role=role, service_keys=services
    )
    await submit_login(client, staff_login)


def _hrefs(html: str, start: str, end: str) -> list[str]:
    part = html[html.index(start) : html.index(end, html.index(start))]
    return [href for href in re.findall(r'href="([^"]+)"', part) if href.startswith(HOME)]


def _menu(html: str) -> list[str]:
    return _hrefs(html, '<aside class="app-side"', "</aside>")


def _bottom(html: str) -> list[str]:
    return _hrefs(html, '<nav class="app-bnav"', "</nav>")


def _hotel_routes() -> list[tuple[str, str]]:
    """Метод и шаблон каждого маршрута отеля, вложенные роутеры развёрнуты."""
    return [
        (method, route.path)
        for route in iter_route_contexts(router.routes)
        if route.path is not None and route.path.startswith("/staff/{tenant_slug}")
        for method in sorted(set(route.methods or ()) & {"GET", "POST"})
    ]


# ---------------------------------------------------------------------------
# Таблица маршрутов
# ---------------------------------------------------------------------------


def test_every_hotel_route_has_a_section_or_is_common() -> None:
    """Новый маршрут кабинета обязан назвать свой раздел: без строки в `sections.py` он
    остался бы вне набора отеля — под набором закрыт у всех, и это видно здесь, а не в отеле."""
    routes = _hotel_routes()

    assert len(routes) > 150
    assert [path for _, path in routes if sections.sections_of(path) == ()] == []


def test_common_routes_are_exactly_these() -> None:
    """Общее — поимённо: страница раздела, попавшая сюда, открылась бы мимо набора."""
    common = {path for _, path in _hotel_routes() if sections.sections_of(path) is None}

    prefix = "/staff/{tenant_slug}"
    assert common == {
        prefix,
        f"{prefix}/login",
        f"{prefix}/superadmin",
        f"{prefix}/sections",
        f"{prefix}/api/sections",
        f"{prefix}/api/sections/ai",
        f"{prefix}/help/unanswered",
        f"{prefix}/problem",
        f"{prefix}/problem/reports",
        f"{prefix}/api/help/ask",
        f"{prefix}/api/session/keepalive",
        # Знак отеля (spec 0115): манифест и картинки — до входа, карточка — у менеджера.
        f"{prefix}/manifest.webmanifest",
        f"{prefix}/mark/{{file_id:uuid}}",
        f"{prefix}/api/cabinet-mark",
        f"{prefix}/api/cabinet-mark/sign",
        f"{prefix}/api/cabinet-mark/remove",
        f"{prefix}/api/cabinet-mark/phone-background",
        f"{prefix}/api/requests/signal",
        f"{prefix}/api/push/subscriptions",
        f"{prefix}/api/push/subscriptions/delete",
        f"{prefix}/api/push/test",
        f"{prefix}/api/passkey-notice/{{passkey_id}}/ack",
        f"{prefix}/api/passkey-notice/{{passkey_id}}/disown",
        f"{prefix}/api/guest-undelivered/{{request_id}}/resolve",
    }


def test_section_keys_are_the_menu_keys() -> None:
    """Ключи набора — ключи `nav_items`: раздел без строки в списке не показали бы ни меню,
    ни экран «Разделы отеля». Сам экран — не раздел, набором не скрывается."""
    assert [entry.key for entry in section_list.SECTIONS] == list(CabinetSection)
    assert set(shell._ACTIVE_BY_TEMPLATE.values()) <= {
        section_list.SCREEN_KEY,
        *(section.value for section in CabinetSection),
    }
    assert set(shell._SET_BOTTOM_LABELS) <= {section.value for section in CabinetSection}


# ---------------------------------------------------------------------------
# Меню, главная, нижняя панель
# ---------------------------------------------------------------------------


async def test_without_a_set_the_menu_is_unchanged(
    client: AsyncClient, portal_hotel: PortalHotel, every_switch_on: None
) -> None:
    await _hotel(portal_hotel.tenant_id, None)
    await submit_login(client, portal_hotel.login)

    page = (await client.get(HOME)).text

    assert {f"{HOME}/requests", f"{HOME}/checkin", f"{HOME}/mentor", f"{HOME}/report"} <= set(
        _menu(page)
    )
    assert _bottom(page) == [HOME, f"{HOME}/requests", f"{HOME}/checkin", f"{HOME}/floors"]
    assert "Требует внимания" in page
    assert "Быстрые действия" in page
    assert "data-silent" not in page


async def test_pilot_set_leaves_only_its_sections(
    client: AsyncClient, portal_hotel: PortalHotel, every_switch_on: None
) -> None:
    """Набор копии отеля: в меню, на главной и в нижней панели — только он, «Обзор» и
    «Сотрудники»; заявок нет нигде — ни карточек, ни «Новой заявки», ни плашек о звуке."""
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)

    page = (await client.get(HOME)).text

    expected = [HOME, f"{HOME}/handover", f"{HOME}/ideas", f"{HOME}/memos", f"{HOME}/team"]
    assert _menu(page) == expected
    assert _bottom(page) == [HOME, f"{HOME}/handover", f"{HOME}/memos", f"{HOME}/ideas"]
    assert _hrefs(page, '<div class="home-quick">', "</section>") == expected[1:]
    assert "Требует внимания" not in page
    assert "Новая заявка" not in page
    assert 'data-kpi="open"' not in page
    assert "К передаче смены" not in page
    assert "data-silent" in page


async def test_pilot_set_for_a_rank_and_file_employee(
    client: AsyncClient, portal_hotel: PortalHotel, every_switch_on: None
) -> None:
    """Сотрудник без стойки: «Передачи смены» и «Сотрудников» у него нет и с набором."""
    await _hotel(portal_hotel.tenant_id)
    await _login_as(client, portal_hotel, StaffRole.STAFF)

    page = (await client.get(HOME)).text

    assert _menu(page) == [HOME, f"{HOME}/ideas", f"{HOME}/memos"]
    assert _bottom(page) == [HOME, f"{HOME}/memos", f"{HOME}/ideas"]


async def test_a_set_does_not_open_a_switched_off_section(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Набор — фильтр, а не замена выключателю: касса выключена на сервере — её нет."""
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)

    assert f"{HOME}/handover" not in _menu((await client.get(HOME)).text)
    assert (await client.get(f"{HOME}/handover")).status_code == 404


# ---------------------------------------------------------------------------
# Прямые адреса
# ---------------------------------------------------------------------------


async def test_every_page_and_action_outside_the_set_is_not_found(
    client: AsyncClient, portal_hotel: PortalHotel, every_switch_on: None
) -> None:
    """Пустой набор: каждый маршрут каждого раздела, страницы и действия, — 404 менеджеру
    отеля, как у раздела с выключенным флагом. Права у него есть — закрывает набор; маршрут,
    подключённый мимо зависимости роутера, ответил бы иначе."""
    await _hotel(portal_hotel.tenant_id, ())
    await submit_login(client, portal_hotel.login)

    answers = {}
    for method, template in _hotel_routes():
        owners = sections.sections_of(template)
        if owners is None or CabinetSection.TEAM in owners:
            continue
        path = re.sub(r"\{[^}]+\}", _ID, template.replace("{tenant_slug}", HOTEL_SLUG))
        body: dict[str, Any] = {"json": {}} if method == "POST" else {}
        with capture_logs() as logs:
            response = await client.request(method, path, headers=SAME_ORIGIN, **body)
        # Событие — а не один код: 404 маршрут с чужим id ответил бы и сам.
        closed = any(entry["event"] == "staff.section_closed" for entry in logs)
        answers[method, template] = (response.status_code, closed)

    assert len(answers) > 130
    assert {route: answer for route, answer in answers.items() if answer != (404, True)} == {}


async def test_the_same_routes_answer_by_themselves_without_a_set(
    client: AsyncClient, portal_hotel: PortalHotel, every_switch_on: None
) -> None:
    """Контроль к тесту выше: без набора страницы разделов открываются, то есть 404 там —
    именно от набора, а не от адреса."""
    await _hotel(portal_hotel.tenant_id, None)
    await submit_login(client, portal_hotel.login)

    for page in ("requests", "checkin", "conversations", "floors", "handover", "lost-found"):
        assert (await client.get(f"{HOME}/{page}")).status_code == 200, page
    for page in ("mentor", "ideas", "memos", "summary", "knowledge", "chat-look", "changes"):
        assert (await client.get(f"{HOME}/{page}")).status_code == 200, page
    for page in ("stats", "report", "team"):
        assert (await client.get(f"{HOME}/{page}")).status_code == 200, page


async def test_sections_of_the_set_and_team_stay_open(
    client: AsyncClient, portal_hotel: PortalHotel, every_switch_on: None
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)

    for path in ("", "/handover", "/memos", "/ideas", "/team"):
        assert (await client.get(f"{HOME}{path}")).status_code == 200, path


async def test_empty_set_keeps_home_and_team(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id, ())
    await submit_login(client, portal_hotel.login)

    assert _menu((await client.get(HOME)).text) == [HOME, f"{HOME}/team"]
    assert (await client.get(f"{HOME}/team")).status_code == 200


async def test_closed_section_still_asks_to_log_in_first(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Без сессии ответ прежний — вход или 401: набор отеля посторонний не узнаёт."""
    await _hotel(portal_hotel.tenant_id)

    page = await client.get(f"{HOME}/checkin")
    action = await client.post(f"{HOME}/api/requests/{_ID}/claim", json={}, headers=SAME_ORIGIN)

    assert page.status_code == 303
    assert page.headers["location"].split("?")[0].endswith("/login")
    assert action.status_code == 401


async def test_set_of_one_hotel_does_not_close_another(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    async with platform_session_scope() as session:
        other = Tenant(slug="other-hotel", name="Other Hotel")
        session.add(other)
        await session.flush()
        other_id = other.id
    staff_login = unique_login()
    await create_staff_user(staff_login, tenant_id=other_id, role=StaffRole.MANAGER)
    await submit_login(client, staff_login, tenant_slug="other-hotel")

    assert (await client.get("/staff/other-hotel/requests")).status_code == 200
    # Чужой отель по-прежнему «нет доступа», а не «не найдено».
    assert (await client.get(f"{HOME}/requests")).status_code == 403


# ---------------------------------------------------------------------------
# Немой раздел и данные скрытого
# ---------------------------------------------------------------------------


async def test_queue_opens_itself_when_guests_place_requests(
    client: AsyncClient, portal_hotel: PortalHotel, guest_requests_on: None
) -> None:
    """Набор задан мимо проверок (psql) или функцию включили позже: просьба гостя не падает
    туда, куда никто не смотрит, — очередь открыта."""
    await _hotel(portal_hotel.tenant_id)
    await _make_request(portal_hotel.tenant_id, "полотенца", room_number="305")
    await submit_login(client, portal_hotel.login)

    page = (await client.get(HOME)).text

    assert f"{HOME}/requests" in _menu(page)
    assert "Требует внимания" in page
    assert (await client.get(f"{HOME}/requests")).status_code == 200
    assert len((await client.get(f"{HOME}/api/requests/signal")).json()["unclaimed"]) == 1


async def test_queue_opens_itself_for_escalations(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Служба эскалаций заводит карточку ЧП и при выключенных заявках (spec 0039 §2)."""
    await _hotel(portal_hotel.tenant_id, escalation_category_key="reception")
    await submit_login(client, portal_hotel.login)

    assert f"{HOME}/requests" in _menu((await client.get(HOME)).text)
    assert (await client.get(f"{HOME}/requests")).status_code == 200


async def test_hidden_queue_is_silent_and_returns_with_its_data(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Скрыт — не удалён: заявка не зовёт, пока раздел закрыт, и на месте, когда вернули."""
    request = await _make_request(portal_hotel.tenant_id, "полотенца", room_number="305")
    await submit_login(client, portal_hotel.login)
    await _hotel(portal_hotel.tenant_id)

    hidden = (await client.get(f"{HOME}/api/requests/signal")).json()
    refused = await _post_action(client, request.id, "claim")
    await _hotel(portal_hotel.tenant_id, None)
    shown = (await client.get(f"{HOME}/api/requests/signal")).json()

    assert (hidden["unclaimed"], hidden["turnovers"], hidden["stalled"]) == ([], [], [])
    assert refused.status_code == 404
    assert [item["id"] for item in shown["unclaimed"]] == [str(request.id)]
    assert (await _post_action(client, request.id, "claim")).status_code == 200


# ---------------------------------------------------------------------------
# Дорога в закрытый раздел из открытого
# ---------------------------------------------------------------------------


async def _accept_invite(client: AsyncClient, hotel: PortalHotel, staff_login: str) -> str:
    grant = await create_invite(
        hotel.tenant_id, StaffRole.STAFF, "Санжар", staff_login, invited_by=hotel.user_id
    )
    response = await client.post(f"/staff/invite/{grant.invite_token}", data={"password": PASSWORD})
    assert response.status_code == 303
    return response.headers["location"]


async def test_invited_employee_lands_on_home_when_queue_is_hidden(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Приглашённый попадал в очередь: под набором это был бы 404 первым экраном."""
    await _hotel(portal_hotel.tenant_id)

    location = await _accept_invite(client, portal_hotel, "SANZ")

    assert location == HOME
    assert (await client.get(location)).status_code == 200


async def test_invited_employee_lands_in_the_queue_when_it_is_open(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id, ("requests",))

    assert await _accept_invite(client, portal_hotel, "SANZ") == f"{HOME}/requests"


async def test_summary_has_no_link_to_a_hidden_queue(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id, ("summary",))
    await submit_login(client, portal_hotel.login)

    page = (await client.get(f"{HOME}/summary")).text

    assert "К очереди заявок" not in page
    assert "На главную" in page


async def test_report_has_no_link_to_a_hidden_knowledge(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_MANAGER_REPORT", "true")
    monkeypatch.setenv("ENABLE_UNANSWERED_QUESTIONS", "true")
    get_settings.cache_clear()
    await _hotel(portal_hotel.tenant_id, ("report",))
    await submit_login(client, portal_hotel.login)

    closed = (await client.get(f"{HOME}/report")).text
    await _hotel(portal_hotel.tenant_id, ("report", "knowledge"))
    opened = (await client.get(f"{HOME}/report")).text

    assert "Вопросы гостей без ответа" in closed
    assert "Справочнике отеля" not in closed
    assert "Справочнике отеля" in opened
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_reception_home_keeps_checkin_card_without_the_queue(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«Заселение» без очереди: карточка раздела остаётся, заявок на главной нет."""
    await _hotel(portal_hotel.tenant_id, ("checkin",))
    await _login_as(client, portal_hotel, StaffRole.STAFF, tuple(RECEPTION))

    page = (await client.get(HOME)).text

    assert 'data-kpi="today"' in page
    assert 'data-kpi="open"' not in page


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/staff/demo-hotel", None),
        ("/staff/demo-hotel/login", None),
        ("/staff/demo-hotel/api/requests/signal", None),
        ("/staff/demo-hotel/requests/new/fields", (CabinetSection.REQUESTS,)),
        ("/staff/demo-hotel/api/requests/signal/x", (CabinetSection.REQUESTS,)),
        ("/staff/demo-hotel/api/orders/1/paid", (CabinetSection.REQUESTS,)),
        ("/staff/demo-hotel/api/turnovers", (CabinetSection.TURNOVERS, CabinetSection.ROOMS)),
        ("/staff/demo-hotel/api", ()),
        ("/staff/demo-hotel/no-such-page", ()),
        # Отель с именем раздела раздел не открывает.
        ("/staff/login/checkin", (CabinetSection.CHECKIN,)),
    ],
)
def test_address_names_its_section(path: str, expected: tuple[CabinetSection, ...] | None) -> None:
    assert sections.sections_of(path) == expected
