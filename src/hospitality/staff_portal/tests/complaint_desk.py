"""Отель с жалобами для тестов кабинета (spec 0119 §11, строка «PR 2»): служба «Работа с
гостями», её сотрудник, ресепшен, горничная и менеджер — каждый в своём браузере."""

from __future__ import annotations

import re
import uuid
from typing import Any, Final

import httpx
from httpx import AsyncClient

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import load_tenant_config, store_tenant_config
from hospitality.platform.config_schema import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import (
    HOTEL_SLUG,
    PortalHotel,
    store_hotel_config,
    submit_login,
)
from tests.test_staff_auth import create_staff_user, unique_login

SERVICE_KEY: Final = "guest-relations"
SERVICE_NAME: Final = "Работа с гостями"
HOME: Final = f"/staff/{HOTEL_SLUG}"
PAGE: Final = f"{HOME}/complaints"
QUEUE: Final = f"{HOME}/requests"
API: Final = f"{HOME}/api/complaints"
WORDS: Final = "горничная нагрубила и ушла"
HEADERS: Final = {"Origin": "https://test", "Content-Type": "application/json"}
PLACES: Final = [{"key": "lift", "names": {"ru": "Лифт", "kk": "Лифт", "en": "Lift"}}]


async def set_complaints(tenant_id: uuid.UUID, **fields: Any) -> None:
    """Блок `complaints` конфига; без аргументов — включено, служба жалоб."""
    block = {"enabled": True, "service_key": SERVICE_KEY, "places": PLACES, **fields}
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate({**config.model_dump(), "complaints": block}),
        )


async def open_desk(hotel: PortalHotel, **config: Any) -> dict[str, uuid.UUID]:
    """Конфиг, службы и включённые жалобы; вернуть id служб по ключу."""
    await store_hotel_config(hotel.tenant_id, **config)
    services = {
        SERVICE_KEY: SERVICE_NAME,
        "housekeeping": "Уборка",
        "maintenance": "Инженерная служба",
        "reception": "Ресепшен",
    }
    ids = {}
    with tenant_context(hotel.tenant_id):
        for key, name in services.items():
            created = await requests_api.create_category(
                requests_api.RequestCategoryCreate(key=key, name=name)
            )
            ids[key] = created.id
    await set_complaints(hotel.tenant_id)
    return ids


async def enter(
    client: AsyncClient,
    hotel: PortalHotel,
    *services: str,
    role: StaffRole = StaffRole.STAFF,
    name: str = "Дана",
) -> uuid.UUID:
    """Войти новым сотрудником этих служб; прежняя сессия браузера забывается."""
    client.cookies.clear()
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=hotel.tenant_id, role=role, service_keys=services, display_name=name
    )
    assert (await submit_login(client, login)).status_code == 303
    return user_id


async def complain(hotel: PortalHotel, **fields: Any) -> feedback_api.ComplaintRead:
    """Жалоба гостя из 512 на сотрудника; `fields` заменяют поля."""
    data = {
        "source": feedback_api.ComplaintSource.GUEST_CHAT,
        "client_key": uuid.uuid4().hex,
        "text": WORDS,
        "cause": feedback_api.ComplaintCause.EMPLOYEE,
        "room_number": "512",
        "room_confirmed": True,
        **fields,
    }
    with tenant_context(hotel.tenant_id):
        return await feedback_api.open_complaint(feedback_api.ComplaintCreate(**data))


async def read_case(hotel: PortalHotel, complaint_id: uuid.UUID) -> feedback_api.ComplaintRead:
    actor = requests_api.ActingUser(user_id=hotel.user_id, display_name="Менеджер")
    with tenant_context(hotel.tenant_id):
        return await feedback_api.get_complaint(
            complaint_id, by=feedback_api.ComplaintStaff(actor=actor, is_manager=True)
        )


async def all_cases(hotel: PortalHotel) -> list[feedback_api.ComplaintRead]:
    actor = requests_api.ActingUser(user_id=hotel.user_id, display_name="Менеджер")
    by = feedback_api.ComplaintStaff(actor=actor, is_manager=True)
    with tenant_context(hotel.tenant_id):
        return [
            case
            for is_open in (True, False)
            for case in await feedback_api.list_complaints(by=by, is_open=is_open, limit=50)
        ]


async def act(
    client: AsyncClient, complaint_id: uuid.UUID, action: str, body: dict[str, Any] | None = None
) -> httpx.Response:
    return await client.post(f"{API}/{complaint_id}/{action}", json=body or {}, headers=HEADERS)


async def record(client: AsyncClient, **fields: Any) -> httpx.Response:
    body = {"client_key": str(uuid.uuid4()), "text": WORDS, "room_number": "512", **fields}
    return await client.post(API, json=body, headers=HEADERS)


def error_code(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


def queue_card(html: str, number: int) -> str:
    """Разметка карточки «Жалоба №N» очереди целиком."""
    found = [
        card
        for card in re.findall(r"<article.*?</article>", html, re.S)
        if f'data-panel-title="Жалоба №{number}"' in card
    ]
    assert len(found) == 1, html
    return str(found[0])
