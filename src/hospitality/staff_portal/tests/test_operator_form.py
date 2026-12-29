"""Значения мастера оператора без браузера (spec 0097 §4): номера, коды, пояса, языки, гонка.

Сегменты путей, которые не годятся в код отеля, выводятся из маршрутов приложения: новый
маршрут `/staff/<слово>/…` без строки в `RESERVED_HOTEL_CODES` роняет тест. `connect_only`
у `onboard_tenant` не даёт мастеру записать профиль поверх отеля, подключённого после
проверки кода, — ни до записи служб, ни под блокировкой.
"""

from __future__ import annotations

import pytest
from fastapi.routing import iter_route_contexts
from sqlalchemy import select

from hospitality.app import create_app
from hospitality.modules.requests.api import list_categories
from hospitality.platform.config import LOCALIZED_TEXT_LANGUAGES, load_tenant_config
from hospitality.platform.models import Tenant
from hospitality.platform.operator_hotels import HOTEL_CODE_PATTERN, RESERVED_HOTEL_CODES
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.operator_form_values import (
    LANGUAGE_LABELS,
    RoomsError,
    country_timezones,
    format_rooms,
    parse_rooms,
    pilot_services,
)
from hospitality.tools import onboard_tenant as tool
from hospitality.tools.onboard_tenant import (
    HotelAlreadyConnectedError,
    ProfileCategory,
    TenantProfile,
    onboard_tenant,
)


def test_reserved_codes_cover_every_fixed_segment_of_staff_and_guest_paths() -> None:
    fixed: set[str] = set()
    for route in iter_route_contexts(create_app().routes):
        # `/operator/hotels/<код>` — карточка отеля в панели рядом с мастером `…/new`.
        for prefix in ("/staff/", "/g/", "/operator/hotels/"):
            if route.path and route.path.startswith(prefix):
                segment = route.path.removeprefix(prefix).split("/", 1)[0]
                if HOTEL_CODE_PATTERN.fullmatch(segment):
                    fixed.add(segment)
    assert fixed, "маршруты кабинета не найдены — проверка ничего не стережёт"
    assert fixed <= RESERVED_HOTEL_CODES, (
        f"впишите в RESERVED_HOTEL_CODES: {fixed - RESERVED_HOTEL_CODES}"
    )


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("", ()),
        ("101, 102\n201;  A1 ", ("101", "102", "201", "A1")),
        ("101-103", ("101", "102", "103")),
        ("09 - 11", ("09", "10", "11")),
        ("9-11", ("9", "10", "11")),
    ],
)
def test_rooms_are_parsed_in_input_order(text: str, numbers: tuple[str, ...]) -> None:
    assert parse_rooms(text) == numbers


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("112-101", "сначала меньший номер"),
        ("101, 101", "повторяется"),
        ("1-2001", "Номеров больше 2000"),
        ("x" * 21, "длиннее 20 знаков"),
    ],
)
def test_bad_rooms_are_refused_with_a_reason(text: str, problem: str) -> None:
    with pytest.raises(RoomsError, match=problem):
        parse_rooms(text)


def test_formatted_rooms_parse_back_to_the_same_sequence() -> None:
    numbers = ("101", "102", "103", "105", "106", "09", "10", "11", "A1", "203", "202")

    text = format_rooms(numbers)

    assert text == "101-103, 105, 106, 09-11, A1, 203, 202"
    assert parse_rooms(text) == numbers


def test_country_timezones_and_language_choices() -> None:
    assert "Asia/Almaty" in country_timezones("KZ")
    assert country_timezones("ZZ") == ()
    assert set(LANGUAGE_LABELS) == set(LOCALIZED_TEXT_LANGUAGES)


def test_pilot_services_come_from_the_public_profile() -> None:
    services = pilot_services()
    assert "reception" in {service.key for service in services}


def _profile() -> TenantProfile:
    return TenantProfile(
        city="Almaty",
        country_code="KZ",
        timezone="Asia/Almaty",
        default_language="ru",
        request_reminder_after_minutes=30,
        categories=(ProfileCategory(key="reception", name="Ресепшен"),),
    )


async def _connect(slug: str, *, connect_only: bool, profile: TenantProfile | None = None) -> None:
    await onboard_tenant(
        slug=slug,
        name="Отель",
        profile=profile or _profile(),
        reception_phone="+7",
        escalation_category_key="reception",
        connect_only=connect_only,
    )


async def test_connect_only_refuses_hotel_connected_before_the_call(
    canonical_database: None,
) -> None:
    await _connect("rassvet", connect_only=False)
    other = _profile().model_copy(
        update={"categories": (ProfileCategory(key="spa", name="Спа"),), "city": "Astana"}
    )

    with pytest.raises(HotelAlreadyConnectedError):
        await onboard_tenant(
            slug="rassvet",
            name="Отель",
            profile=other,
            reception_phone="+7",
            escalation_category_key="spa",
            connect_only=True,
        )

    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == "rassvet"))
        assert tenant_id is not None
        assert (await load_tenant_config(session, tenant_id)).profile.city == "Almaty"
    with tenant_context(tenant_id):
        assert [category.key for category in await list_categories()] == ["reception"]


async def test_connect_only_refuses_under_the_lock_when_config_appeared_after_check(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Конфиг появился между проверкой кода и записью: отказ под блокировкой строки."""
    await _connect("rassvet", connect_only=False)

    async def _passed(slug: str) -> None:
        del slug

    monkeypatch.setattr(tool, "_refuse_connected", _passed)
    with pytest.raises(HotelAlreadyConnectedError):
        await _connect(
            "rassvet",
            connect_only=True,
            profile=_profile().model_copy(update={"city": "Astana"}),
        )

    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == "rassvet"))
        assert tenant_id is not None
        assert (await load_tenant_config(session, tenant_id)).profile.city == "Almaty"
