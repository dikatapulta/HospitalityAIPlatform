"""Мастер «Подключить отель» и правка профиля (spec 0097 §4, §5, §10).

Форма отправляется так, как её отправит браузер (`operator_wizard_browser`): поля всех
шагов со страницы и одна нажатая кнопка. Новый отель — тенант, службы, конфиг и событие
`hotel_connected` от оператора; плохой или занятый код — отказ до записи; оборванная
попытка продолжается. Сохранение профиля без правок не меняет ни одного поля конфига
(по `TenantConfig.model_fields`, образец — `tests/test_onboard_profile_from_config.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select

from hospitality.modules.requests.api import RequestCategoryCreate, create_category, list_categories
from hospitality.platform.config import TenantConfig, load_tenant_config, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import (
    HOTEL_NAME,
    HOTEL_SLUG,
    PortalHotel,
    submit_login,
)
from hospitality.staff_portal.tests.operator_wizard_browser import (
    SAME_ORIGIN,
    form_fields,
    operator_session,
    press,
)
from tests.test_onboard_profile_from_config import _FULL, _SWITCHED_OFF

NEW = "/operator/hotels/new"
PROFILE = f"/operator/hotels/{HOTEL_SLUG}/profile"
NEXT = ("go", "2")


@pytest.fixture
def panel_on() -> Iterator[None]:
    patcher = pytest.MonkeyPatch()
    patcher.setattr(get_settings(), "enable_operator_panel", True)
    yield
    patcher.undo()


async def _tenant_count() -> int:
    async with platform_session_scope() as session:
        return int(await session.scalar(select(func.count()).select_from(Tenant)) or 0)


async def _config(slug: str) -> TenantConfig:
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == slug))
        assert tenant_id is not None
        return await load_tenant_config(session, tenant_id)


async def _events() -> list[OutboxEvent]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_name == "staff.superadmin_acted")
            .order_by(OutboxEvent.occurred_at)
        )
        return list(rows)


def _current_step(page: Response) -> str:
    marker = 'aria-current="step">'
    assert marker in page.text, page.text
    return page.text.split(marker, 1)[1].split("<", 1)[0]


async def _walk_to_reception(client: AsyncClient, page: Response, path: str) -> Response:
    """Шаги 1 → 4 кнопкой «Далее», ничего не меняя."""
    for target in ("2", "3", "4"):
        page = await press(client, path, page, ("go", target))
        assert page.status_code == 200, page.text
    return page


async def test_new_hotel_walks_four_steps_and_connects(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await operator_session(client)
    start = await client.get(NEW)
    assert start.status_code == 200 and _current_step(start) == "1. Отель"

    services = await press(client, NEW, start, NEXT, name="Рассвет", slug="Rassvet", city="Almaty")
    assert _current_step(services) == "2. Службы"
    services = await press(client, NEW, services, ("pilot_set", "1"))
    assert "reception" in services.text and "Инженерная служба" in services.text
    rooms = await press(client, NEW, services, ("go", "3"))
    reception = await press(client, NEW, rooms, ("go", "4"), rooms="101-103, 201")
    assert _current_step(reception) == "4. Ресепшен"
    saved = await press(
        client,
        NEW,
        reception,
        ("save", "1"),
        reception_phone="+7 727 000 00 00",
        room_dial="0",
        escalation="reception",
    )

    assert saved.status_code == 303, saved.text
    assert saved.headers["location"] == "/operator/hotels/rassvet/manager?connected=1"
    config = await _config("rassvet")
    assert config.reception_phone == "+7 727 000 00 00" and config.reception_room_dial == "0"
    assert config.escalation_category_key == "reception"
    assert [room.number for room in config.hotel_rooms] == ["101", "102", "103", "201"]
    assert config.category_hints["reception"]  # подсказки набора пилота дошли до конфига
    events = await _events()
    assert [event.payload["kind"] for event in events] == ["hotel_connected"]
    manager_step = await client.get(saved.headers["location"])
    assert "Отель «Рассвет» подключён." in manager_step.text
    assert "Пригласить менеджера" in manager_step.text
    assert "/operator/hotels/rassvet/profile" in (await client.get("/operator")).text


@pytest.mark.parametrize(
    ("slug", "status", "text"),
    [
        ("ab", 422, "Код — 3–30 знаков"),
        ("9hotel", 422, "Код — 3–30 знаков"),
        ("login", 422, "Этот код занят адресом сайта — выберите другой."),
        (HOTEL_SLUG, 409, "Этот код уже занят."),
    ],
)
async def test_bad_or_taken_code_is_refused_before_any_write(
    portal_hotel: PortalHotel,
    client: AsyncClient,
    panel_on: None,
    slug: str,
    status: int,
    text: str,
) -> None:
    await _store(portal_hotel.tenant_id, _FULL)
    await operator_session(client)
    before = await _tenant_count()
    start = await client.get(NEW)

    refused = await press(client, NEW, start, ("go", "4"), name="Отель", slug=slug, city="X")

    assert refused.status_code == status
    assert text in refused.text and _current_step(refused) == "1. Отель"
    assert await _tenant_count() == before


async def test_forward_stops_at_first_step_with_errors_back_does_not_check(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await operator_session(client)
    start = await client.get(NEW)
    services = await press(client, NEW, start, NEXT, name="Отель", slug="otel", city="Almaty")

    jumped = await press(client, NEW, services, ("go", "4"))
    back = await press(client, NEW, jumped, ("go", "1"), city="")

    assert jumped.status_code == 422 and _current_step(jumped) == "2. Службы"
    assert "Добавьте хотя бы одну службу." in jumped.text
    assert back.status_code == 200 and _current_step(back) == "1. Отель"


async def test_reception_step_requires_phone_and_escalation(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await operator_session(client)
    page = await press(client, NEW, await client.get(NEW), NEXT, name="O", slug="otel", city="A")
    page = await press(client, NEW, page, ("pilot_set", "1"))
    page = await press(client, NEW, page, ("go", "4"))

    refused = await press(client, NEW, page, ("save", "1"))

    assert refused.status_code == 422
    assert "Впишите телефон ресепшена" in refused.text
    assert "Выберите, куда идёт гость, которому нужен человек." in refused.text
    assert await _tenant_count() == 0


async def test_unfinished_connection_is_continued(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    """Тенант без конфига — оборванная попытка: мастер её завершает, а не отказывает."""
    await operator_session(client)
    hotels = await client.get("/operator")
    assert f"{NEW}?code={HOTEL_SLUG}" in hotels.text and "Продолжить подключение" in hotels.text
    assert (await client.get(PROFILE)).headers["location"] == f"{NEW}?code={HOTEL_SLUG}"

    start = await client.get(f"{NEW}?code={HOTEL_SLUG}")
    assert ("slug", HOTEL_SLUG) in form_fields(start.text)
    page = await press(client, NEW, start, NEXT, city="Almaty")
    page = await press(client, NEW, page, ("pilot_set", "1"))
    page = await press(client, NEW, page, ("go", "4"))
    saved = await press(
        client, NEW, page, ("save", "1"), reception_phone="+7", escalation="telegram"
    )

    assert saved.status_code == 303
    config = await _config(HOTEL_SLUG)
    assert config.escalation_telegram_only and config.escalation_category_key is None
    assert [event.tenant_id for event in await _events()] == [portal_hotel.tenant_id]
    async with platform_session_scope() as session:
        tenant = await session.get(Tenant, portal_hotel.tenant_id)
        assert tenant is not None and tenant.name == HOTEL_NAME


async def _store(tenant_id: uuid.UUID, raw: dict[str, Any]) -> TenantConfig:
    config = TenantConfig.model_validate(raw)
    with tenant_context(tenant_id):
        for key in ("fnb", "housekeeping", "reception"):
            await create_category(RequestCategoryCreate(key=key, name=key.title()))
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)
    return config


@pytest.mark.parametrize("overrides", [{}, _SWITCHED_OFF], ids=["full", "switched-off"])
async def test_profile_saved_without_edits_keeps_every_field(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None, overrides: dict[str, Any]
) -> None:
    before = await _store(portal_hotel.tenant_id, {**_FULL, **overrides})
    await operator_session(client)
    page = await client.get(PROFILE)
    assert page.status_code == 200 and "Ключ и название подключённой службы" in page.text

    saved = await press(
        client, PROFILE, await _walk_to_reception(client, page, PROFILE), ("save", "1")
    )

    assert saved.status_code == 303 and saved.headers["location"] == f"/operator?saved={HOTEL_SLUG}"
    after = await _config(HOTEL_SLUG)
    changed = {
        name for name in TenantConfig.model_fields if getattr(before, name) != getattr(after, name)
    }
    assert changed == set()
    assert [event.payload["kind"] for event in await _events()] == ["hotel_profile_saved"]
    hotels = await client.get(saved.headers["location"])
    assert f"Профиль отеля «{HOTEL_NAME}» сохранён." in hotels.text


async def test_profile_rooms_edit_keeps_type_and_side_of_remaining(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    await _store(portal_hotel.tenant_id, _FULL)
    await operator_session(client)
    page = await press(client, PROFILE, await client.get(PROFILE), ("go", "3"))
    page = await press(client, PROFILE, page, ("go", "4"), rooms="101, 102")

    assert (await press(client, PROFILE, page, ("save", "1"))).status_code == 303

    rooms = (await _config(HOTEL_SLUG)).hotel_rooms
    assert [(room.number, room.room_type, room.side) for room in rooms] == [
        ("101", "Люкс", "Горы"),
        ("102", None, None),
    ]


async def test_profile_new_service_is_added_and_connected_names_stay(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    """Новая служба заводится; название подключённой из формы не читается (§4)."""
    await _store(portal_hotel.tenant_id, _FULL)
    await operator_session(client)
    page = await press(client, PROFILE, await client.get(PROFILE), ("add_service", "1"))
    fields = _replace_first(form_fields(page.text), "service_name", "Fnb", "Переименовано")
    fields = _replace_first(fields, "service_key", "", "spa")
    fields = _replace_first(fields, "service_name", "", "Спа")
    page = await client.post(PROFILE, data=_listed([*fields, ("go", "4")]), headers=SAME_ORIGIN)
    assert page.status_code == 200, page.text

    assert (await press(client, PROFILE, page, ("save", "1"))).status_code == 303

    with tenant_context(portal_hotel.tenant_id):
        names = {category.key: category.name for category in await list_categories()}
    assert names == {
        "fnb": "Fnb",
        "housekeeping": "Housekeeping",
        "reception": "Reception",
        "spa": "Спа",
    }


def _replace_first(
    fields: list[tuple[str, str]], name: str, old: str, new: str
) -> list[tuple[str, str]]:
    index = fields.index((name, old))
    return [*fields[:index], (name, new), *fields[index + 1 :]]


def _listed(fields: list[tuple[str, str]]) -> dict[str, list[str]]:
    data: dict[str, list[str]] = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    return data


@pytest.mark.parametrize(
    ("step", "field", "text"),
    [
        ("1. Отель", "owner_name", "После подключения это поле не очищается"),
        ("4. Ресепшен", "room_dial", "После подключения это поле не очищается"),
    ],
)
async def test_profile_does_not_pretend_to_clear_carried_field(
    portal_hotel: PortalHotel,
    client: AsyncClient,
    panel_on: None,
    step: str,
    field: str,
    text: str,
) -> None:
    """Пустое поле `build_config` перенёс бы из прежнего конфига — отказ, а не тихий перенос."""
    before = await _store(portal_hotel.tenant_id, _FULL)
    await operator_session(client)
    values = {field: ""} | ({"owner_bin": ""} if field == "owner_name" else {})

    refused = await press(client, PROFILE, await client.get(PROFILE), ("save", "1"), **values)

    assert refused.status_code == 422 and _current_step(refused) == step
    assert text in refused.text
    assert await _config(HOTEL_SLUG) == before


async def test_profile_of_unknown_hotel_is_404(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await operator_session(client)
    assert (await client.get("/operator/hotels/nope/profile")).status_code == 404


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
async def test_forms_refuse_foreign_origin_before_writing(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None, origin: str
) -> None:
    before = await _store(portal_hotel.tenant_id, _FULL)
    await operator_session(client)
    page = await client.get(PROFILE)
    data = _listed([*form_fields(page.text), ("city", "Evil"), ("save", "1")])
    new_data = {"name": "Отель", "slug": "evil", "city": "X", "save": "1"}

    profile = await client.post(PROFILE, data=data, headers={"origin": origin})
    created = await client.post(NEW, data=new_data, headers={"origin": origin})

    assert profile.status_code == 403 and created.status_code == 403
    assert await _config(HOTEL_SLUG) == before
    assert await _tenant_count() == 1


async def test_wizard_without_operator_session_goes_to_login(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    """Сессия кабинета отеля — не сессия оператора; без неё ничего не пишется."""
    assert (await submit_login(client, portal_hotel.login)).status_code == 303
    for method, path in (("GET", NEW), ("POST", NEW), ("GET", PROFILE), ("POST", PROFILE)):
        data = {"name": "O", "slug": "otel", "save": "1"} if method == "POST" else None
        response = await client.request(method, path, data=data, headers=SAME_ORIGIN)
        assert response.status_code == 303, (method, path)
        assert response.headers["location"] == "/operator/login"
    assert await _tenant_count() == 1
