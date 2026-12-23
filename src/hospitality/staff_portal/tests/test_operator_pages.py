"""Панель оператора `/operator/…` (spec 0097 §2, §3, §7, §10): дверь, выход, «Отели».

Выключатель, cookie `path=/operator`, CSRF-щит форм до записи, переход на вход без
сессии, список отелей и граница с кабинетом отеля: оператор в `/staff/{код}/…` без
доступа, а вход оператора не гасит сессию кабинета в том же браузере.
"""

from __future__ import annotations

from collections.abc import Iterator
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffSession, Tenant
from hospitality.platform.operator_auth import OPERATOR_SESSION_COOKIE
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.tests.conftest import (
    HOTEL_NAME,
    HOTEL_SLUG,
    PortalHotel,
    submit_login,
)
from tests.conftest import FakeRateLimitRedis
from tests.test_operator_auth import create_operator, current_code
from tests.test_staff_auth import PASSWORD, unique_login

SAME_ORIGIN = {"origin": "https://test"}
OPERATOR_PATHS = (
    ("GET", "/operator"),
    ("GET", "/operator/login"),
    ("POST", "/operator/login"),
    ("POST", "/operator/logout"),
)


@pytest.fixture
def panel_on() -> Iterator[None]:
    """Выключатель на объекте настроек: зависимость читает его на каждом запросе."""
    patcher = pytest.MonkeyPatch()
    patcher.setattr(get_settings(), "enable_operator_panel", True)
    yield
    patcher.undo()


async def _operator_session(client: AsyncClient) -> str:
    operator = unique_login()
    _, secret = await create_operator(operator)
    response = await client.post(
        "/operator/login",
        data={"login": operator.lower(), "password": PASSWORD, "code": current_code(secret)},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/operator"
    return operator


async def _session_count() -> int:
    async with platform_session_scope() as session:
        return int(await session.scalar(select(func.count()).select_from(StaffSession)) or 0)


async def test_panel_off_answers_404_everywhere(
    canonical_database: None, client: AsyncClient
) -> None:
    assert get_settings().enable_operator_panel is False
    for method, path in OPERATOR_PATHS:
        response = await client.request(method, path, headers=SAME_ORIGIN)
        assert response.status_code == 404, (method, path)


async def test_login_sets_operator_cookie_and_opens_hotels(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    form = await client.get("/operator/login")
    assert form.status_code == 200
    assert "Панель оператора" in form.text and "Код из приложения" in form.text
    assert form.headers["cache-control"] == "no-store"

    operator = unique_login()
    _, secret = await create_operator(operator)
    response = await client.post(
        "/operator/login",
        data={"login": operator, "password": PASSWORD, "code": current_code(secret)},
        headers=SAME_ORIGIN,
    )

    assert response.status_code == 303
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{OPERATOR_SESSION_COOKIE}=")
    assert "Path=/operator" in cookie and "HttpOnly" in cookie and "Secure" in cookie
    assert "Max-Age=3600" in cookie
    hotels = await client.get("/operator")
    assert hotels.status_code == 200
    assert HOTEL_NAME in hotels.text and HOTEL_SLUG in hotels.text
    assert "Подключение не завершено" in hotels.text  # у стенда кабинета конфига нет
    # Уже вошёл — форма входа ведёт сразу в «Отели».
    again = await client.get("/operator/login")
    assert again.status_code == 303 and again.headers["location"] == "/operator"


async def test_hotels_shows_connection_date_of_configured_hotel(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            portal_hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
            ),
        )
        tenant = await session.get(Tenant, portal_hotel.tenant_id)
        assert tenant is not None
        expected = tenant.created_at.astimezone(ZoneInfo("Asia/Almaty")).strftime("%d.%m.%Y")
    await _operator_session(client)

    hotels = await client.get("/operator")

    assert expected in hotels.text
    assert "Подключение не завершено" not in hotels.text


async def test_wrong_code_shows_one_text_and_no_session(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    operator = unique_login()
    _, secret = await create_operator(operator)
    wrong = str((int(current_code(secret)) + 1) % 1_000_000).zfill(6)

    response = await client.post(
        "/operator/login",
        data={"login": operator, "password": PASSWORD, "code": wrong},
        headers=SAME_ORIGIN,
    )

    assert response.status_code == 401
    assert "Неверный логин, пароль или код." in response.text
    assert operator in response.text  # введённый логин остаётся в поле
    assert OPERATOR_SESSION_COOKIE not in response.headers.get("set-cookie", "")
    empty = await client.post("/operator/login", data={"login": operator}, headers=SAME_ORIGIN)
    assert empty.status_code == 422 and "Введите логин, пароль и код." in empty.text


async def test_rate_limit_text_has_no_known_device_hint(
    canonical_database: None, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """У двери оператора знакомого устройства нет — и подсказки о нём в тексте лимита."""
    monkeypatch.setenv("STAFF_LOGIN_RATE_LIMIT_ATTEMPTS", "1")
    fake_redis = FakeRateLimitRedis()  # один на тест: счёт должен копиться
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(get_settings(), "enable_operator_panel", True)
        operator = unique_login()
        await create_operator(operator)
        data = {"login": operator, "password": "wrong-password-123", "code": "000000"}
        first = await client.post("/operator/login", data=data, headers=SAME_ORIGIN)
        limited = await client.post("/operator/login", data=data, headers=SAME_ORIGIN)
    finally:
        get_settings.cache_clear()

    assert first.status_code == 401
    assert limited.status_code == 429
    assert "Подождите несколько минут." in limited.text and "устройства" not in limited.text


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
async def test_forms_refuse_foreign_origin_before_writing(
    canonical_database: None, client: AsyncClient, panel_on: None, origin: str
) -> None:
    """CSRF-щит (spec 0097 §10): чужой `Origin` и `Origin: null` — 403 до записи."""
    operator = unique_login()
    _, secret = await create_operator(operator)

    login_attempt = await client.post(
        "/operator/login",
        data={"login": operator, "password": PASSWORD, "code": current_code(secret)},
        headers={"origin": origin},
    )
    assert login_attempt.status_code == 403
    assert await _session_count() == 0

    await _operator_session(client)
    logout_attempt = await client.post("/operator/logout", headers={"origin": origin})
    assert logout_attempt.status_code == 403
    assert (await client.get("/operator")).status_code == 200  # сессия жива


async def test_logout_closes_operator_session(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await _operator_session(client)

    response = await client.post("/operator/logout", headers=SAME_ORIGIN)

    assert response.status_code == 303 and response.headers["location"] == "/operator/login"
    assert f'{OPERATOR_SESSION_COOKIE}=""' in response.headers["set-cookie"]
    hotels = await client.get("/operator")
    assert hotels.status_code == 303 and hotels.headers["location"] == "/operator/login"


async def test_hotels_without_operator_session_goes_to_login(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    """Сессия кабинета отеля — не сессия оператора, даже подложенная в его cookie."""
    assert (await submit_login(client, portal_hotel.login)).status_code == 303
    staff_token = client.cookies.get("staff_session")
    assert staff_token
    client.cookies.set(OPERATOR_SESSION_COOKIE, staff_token, domain="test", path="/operator")

    response = await client.get("/operator")

    assert response.status_code == 303 and response.headers["location"] == "/operator/login"


async def test_operator_has_no_hotel_cabinet_and_keeps_staff_session(
    portal_hotel: PortalHotel, client: AsyncClient, second_client: AsyncClient, panel_on: None
) -> None:
    # Сессия кабинета отеля в том же браузере вход оператора не гасит.
    assert (await submit_login(client, portal_hotel.login)).status_code == 303
    await _operator_session(client)
    assert (await client.get(f"/staff/{HOTEL_SLUG}/team")).status_code == 200

    # Токен оператора в cookie кабинета — членства нет, отеля ему не открыть.
    await _operator_session(second_client)
    operator_token = second_client.cookies.get(OPERATOR_SESSION_COOKIE)
    assert operator_token
    second_client.cookies.set("staff_session", operator_token, domain="test", path="/staff")
    cabinet = await second_client.get(f"/staff/{HOTEL_SLUG}/team")
    assert cabinet.status_code == 303
    assert cabinet.headers["location"] == f"/staff/{HOTEL_SLUG}/login"
