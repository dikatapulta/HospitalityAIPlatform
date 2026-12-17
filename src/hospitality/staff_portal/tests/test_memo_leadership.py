"""Отметка «Руководство» (spec 0077 §6, #1394): ставит менеджер в «Сотрудниках» — галочка
только у старшего, запрос без неё отметку не меняет; объяснение у отмеченного требует только
отмеченный с этапом подписи выше — форма другим его не предлагает, API отказывает
`leadership`, а у неотмеченных всё по-прежнему."""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from httpx import AsyncClient, Response
from sqlalchemy import select

from hospitality.platform.models import StaffRole, TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal import team
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_explanations import PHOTO, _demand, _with_services
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    HOME,
    MEMOS,
    SAME_ORIGIN,
    _hotel,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD

ADMIN = ("housekeeping",)
CHIP = f'<span class="team-services">{team.LEADERSHIP_CHIP}</span>'


async def _seat(
    manager: AsyncClient, user_id: uuid.UUID, stage: int | None, leadership: bool | None
) -> Response:
    body: dict[str, object] = {"stage": stage, "required": False, "password": PASSWORD}
    if leadership is not None:
        body["leadership"] = leadership
    return await manager.post(
        f"{HOME}/api/team/members/{user_id}/memo-stage", json=body, headers=SAME_ORIGIN
    )


async def _leadership(user_id: uuid.UUID) -> bool:
    async with platform_session_scope() as session:
        stored = await session.scalar(
            select(TenantMembership.memo_leadership).where(TenantMembership.user_id == user_id)
        )
    return bool(stored)


async def _refusal(client: AsyncClient, employee_id: uuid.UUID) -> str:
    refused = await client.post(
        f"{API}/demands",
        data={"employee_id": str(employee_id)},
        files={"photo": ("demand.png", PHOTO, "image/png")},
        headers=SAME_ORIGIN,
    )
    assert refused.status_code == 422, refused.text
    reason: str = refused.json()["error"]["details"][0]["reason"]
    return reason


async def test_leadership_mark_and_demand_rule(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    await _hotel(portal_hotel.tenant_id)
    plain, director, chief, manager = (
        stand["author"],
        stand["signer"],
        stand["stranger"],
        stand["boss"],
    )
    plain_id = await _with_services(plain, portal_hotel, "Ерлан Старший", StaffRole.SENIOR, ADMIN)
    director_id = await _with_services(
        director, portal_hotel, "Гульнара Директор", StaffRole.SENIOR, ADMIN
    )
    chief_id = await _with_services(chief, portal_hotel, "Сауле Главбух", StaffRole.SENIOR, ADMIN)
    await submit_login(manager, portal_hotel.login)

    assert (await _seat(manager, director_id, 8, True)).status_code == 200
    assert (await _seat(manager, chief_id, 7, True)).status_code == 200
    assert await _leadership(director_id) and await _leadership(chief_id)
    # Без поля отметка не меняется: так шлёт форма у строки не старшего.
    assert (await _seat(manager, director_id, 8, None)).status_code == 200
    assert await _leadership(director_id)

    page = (await manager.get(f"{HOME}/team")).text
    assert page.count('name="leadership"') == 3  # три старших; у менеджера галочки нет
    assert page.count(CHIP) == 2 and team.LEADERSHIP_HINT in page

    # Старший без отметки: отмеченных в форме нет, API отказывает.
    form = (await plain.get(f"{MEMOS}/demands/new")).text
    assert "Гульнара Директор" not in form and "Сауле Главбух" not in form
    assert texts.DEMAND_SENIOR_HINT in form and 'data-msg-leadership="' in form
    assert await _refusal(plain, director_id) == "leadership"

    # Отмеченный с этапом 8 — у отмеченного с этапом 7 и у неотмеченного; обратно — нет.
    form = (await director.get(f"{MEMOS}/demands/new")).text
    assert "Сауле Главбух" in form and "Ерлан Старший" in form
    await _demand(director, chief_id)
    await _demand(director, plain_id)
    assert "Гульнара Директор" not in (await chief.get(f"{MEMOS}/demands/new")).text
    assert await _refusal(chief, director_id) == "leadership"

    # Менеджер — у любого, отметка его не держит; снятая отметка возвращает прежнее правило.
    await _demand(manager, director_id)
    assert (await _seat(manager, director_id, 8, False)).status_code == 200
    await _demand(plain, director_id)
