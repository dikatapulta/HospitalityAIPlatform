"""Должность и этап подписи в приглашении сотрудника (#1328): поля формы — только при
записках, проверки — как у строки сотрудника; при входе по ссылке значения переходят на
учётку, должность в приглашении стирается; должность видна под именем в «Сотрудниках» и в
выборе получателей записки."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from structlog.testing import capture_logs

from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffInvite, TenantMembership
from hospitality.platform.staff_invites import accept_invite
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (
    HOME,
    MEMOS,
    SAME_ORIGIN,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.test_staff_auth import PASSWORD, unique_login

TEAM = f"{HOME}/team"
INVITE_FIELD = 'name="memo_stage"'


async def _services(tenant_id: uuid.UUID) -> None:
    with tenant_context(tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="housekeeping", name="Уборка и бельё")
        )


async def _invite(client: AsyncClient, **memo: Any) -> tuple[Response, str]:
    staff_login = unique_login()
    response = await client.post(
        f"{HOME}/api/team/invites",
        json={
            "invited_name": "Дана Инженер",
            "login": staff_login,
            "role_key": "senior",
            "service_keys": ["housekeeping"],
            **memo,
        },
        headers=SAME_ORIGIN,
    )
    return response, staff_login


async def _stored_invite(staff_login: str) -> tuple[str | None, int | None, bool]:
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(
                    StaffInvite.job_title, StaffInvite.memo_stage, StaffInvite.memo_stage_required
                ).where(StaffInvite.login == staff_login.upper())
            )
        ).one()
    return row[0], row[1], row[2]


async def test_invite_carries_title_and_stage_to_member(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _services(portal_hotel.tenant_id)
    author, manager = stand["author"], stand["boss"]
    await _member(author, portal_hotel, "Айгуль Автор")
    await submit_login(manager, portal_hotel.login)
    assert INVITE_FIELD in (await manager.get(TEAM)).text

    created, staff_login = await _invite(
        manager,
        job_title="  Главный\n инженер ",
        memo_stage=2,
        memo_stage_required=True,
        password=PASSWORD,  # место в записках — с паролем того, кто приглашает (sec#44)
    )
    assert created.status_code == 200, created.text
    assert await _stored_invite(staff_login) == ("Главный инженер", 2, True)
    pending = (await manager.get(TEAM)).text
    assert '<span class="team-title">Главный инженер</span>' in pending
    assert "этап 2, обязательный" in pending

    token = created.json()["invite_url"].rsplit("/", 1)[-1]
    with capture_logs() as logs:
        accepted = await accept_invite(token, password=PASSWORD)
    async with platform_session_scope() as session:
        membership = await session.scalar(
            select(TenantMembership).where(TenantMembership.user_id == accepted.user_id)
        )
    assert membership is not None
    assert (membership.job_title, membership.memo_stage, membership.memo_stage_required) == (
        "Главный инженер",
        2,
        True,
    )
    assert await _stored_invite(staff_login) == (None, 2, True)  # второй копии PII нет
    events = {entry["event"]: entry for entry in logs}
    assert events["staff.member_job_title_changed"]["actor_user_id"] == str(portal_hotel.user_id)
    assert events["staff.member_memo_stage_changed"]["stage"] == 2
    assert "Главный инженер" not in str(logs)  # должность — PII, в лог не пишется

    team_page = (await manager.get(TEAM)).text
    assert team_page.count('<span class="team-title">Главный инженер</span>') == 1
    draft = (await author.get(f"{MEMOS}/new")).text
    assert "<span data-person-main>Главный инженер</span>" in draft  # должность — основной строкой


async def test_invite_memo_fields_checked_and_only_with_memos(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _services(portal_hotel.tenant_id)
    manager = stand["boss"]
    await submit_login(manager, portal_hotel.login)

    for bad in ({"memo_stage": 0}, {"memo_stage": 10}, {"job_title": "Д" * 121}):
        refused, _ = await _invite(manager, password=PASSWORD, **bad)
        assert refused.status_code == 422, bad
    lone, staff_login = await _invite(manager, job_title="   ", memo_stage_required=True)
    assert lone.status_code == 200
    assert await _stored_invite(staff_login) == (None, None, False)  # «обязательный» без этапа

    # Записки выключены — полей нет, должность и этап — 404, приглашение без них — как раньше.
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert INVITE_FIELD not in (await manager.get(TEAM)).text
    for memo in ({"job_title": "Директор"}, {"memo_stage": 1}):
        refused, _ = await _invite(manager, password=PASSWORD, **memo)
        assert refused.status_code == 404, memo
    plain, _ = await _invite(manager)
    assert plain.status_code == 200
