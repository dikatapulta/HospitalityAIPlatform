"""«Изменить имя» в «Сотрудниках» и снимок имени в записке (#1335).

Менеджер переименовывает учётку — и себя; строка «Изменено имя» в журнале с «было → стало»;
то же имя — не действие. Подписанная записка остаётся с именем и должностью на день подписи —
на карточке и печатном листе; не ответивший получатель и «Сотрудники» — с нынешним именем.
Права: старший — 403, строка суперадмина — ERR-AUTH-013, чужой отель, отключённый и учётка
двух отелей — ERR-AUTH-008, пустое и длинное имя — 422, без своего origin — 403.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from httpx import AsyncClient, Response
from sqlalchemy import select, update

from hospitality.platform.models import (
    MembershipStatus,
    StaffAction,
    StaffActionLog,
    StaffRole,
    Tenant,
    TenantMembership,
    User,
)
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_print import _set_title, _sheet
from hospitality.staff_portal.tests.test_memos_screens import (
    HOME,
    MEMOS,
    SAME_ORIGIN,
    _confirmed,
    _draft,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stages,
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

TEAM = f"{HOME}/team"
CHANGES = f"{HOME}/changes"


async def _rename(
    client: AsyncClient, user_id: uuid.UUID, name: str, *, origin: bool = True
) -> Response:
    return await client.post(
        f"{HOME}/api/team/members/{user_id}/display-name",
        json={"display_name": name, "password": PASSWORD},
        headers=SAME_ORIGIN if origin else {},
    )


async def _name(user_id: uuid.UUID) -> str:
    async with platform_session_scope() as session:
        name: str = (
            await session.execute(select(User.display_name).where(User.id == user_id))
        ).scalar_one()
        return name


async def _journal(hotel: PortalHotel) -> list[tuple[uuid.UUID | None, str | None, str | None]]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                select(
                    StaffActionLog.subject_user_id,
                    StaffActionLog.subject_name,
                    StaffActionLog.subject_name_to,
                )
                .where(StaffActionLog.action == StaffAction.MEMBER_RENAMED)
                .order_by(StaffActionLog.occurred_at)
            )
            return [(row[0], row[1], row[2]) for row in rows]


async def test_rename_keeps_signed_names_and_is_journaled(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, signer, boss, manager = (
        stand["author"],
        stand["signer"],
        stand["boss"],
        stand["stranger"],
    )
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    signer_id = await _member(signer, portal_hotel, "Финансовый директор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    await submit_login(manager, portal_hotel.login)
    assert (await _set_title(manager, signer_id, "Финансовый директор")).status_code == 200
    memo_id = await _draft(author, boss_id, [signer_id])
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(signer, memo_id, {"kind": "sign"}) == "signing"

    renamed = await _rename(manager, signer_id, "  Иванова\n Асель ")
    assert renamed.status_code == 200, renamed.text
    assert await _name(signer_id) == "Иванова Асель"
    assert (await _set_title(manager, signer_id, "Директор по финансам")).status_code == 200
    assert (await _rename(manager, author_id, "Айгуль Сейтова")).status_code == 200
    assert (await _rename(manager, boss_id, "Ерлан Бекович")).status_code == 200
    own_name = await _name(portal_hotel.user_id)
    me = await _rename(manager, portal_hotel.user_id, "Менеджер Новый")  # себе — можно
    assert me.status_code == 200
    assert (await _rename(manager, author_id, "Айгуль Сейтова")).status_code == 200  # то же

    assert await _journal(portal_hotel) == [
        (signer_id, "Финансовый директор", "Иванова Асель"),
        (author_id, "Айгуль Автор", "Айгуль Сейтова"),
        (boss_id, "Ерлан Старший", "Ерлан Бекович"),
        (portal_hotel.user_id, own_name, "Менеджер Новый"),
    ]
    changes = (await manager.get(CHANGES)).text
    assert "Изменено имя" in changes and "Айгуль Автор → Айгуль Сейтова" in changes
    team = (await manager.get(TEAM)).text
    assert 'value="Иванова Асель"' in team and "data-name-form" in team

    # Подписавшие — имя и должность на день подписи; не ответивший — нынешнее имя.
    sheet = await _sheet(boss, memo_id)
    assert "<dt>От</dt><dd>Айгуль Автор (Сотрудник)</dd>" in sheet
    assert "Финансовый директор<small>Финансовый директор</small>" in sheet
    assert "Иванова" not in sheet and "Сейтова" not in sheet
    assert "<dt>Кому</dt><dd>Ерлан Бекович (" in sheet
    # Лист карточки; в списке слева от него имена нынешние, как в реестре (#1683).
    card = (await boss.get(f"{MEMOS}/{memo_id}")).text.partition("data-memo-card")[2]
    assert "Айгуль Автор" in card and "Финансовый директор" in card
    assert "Ерлан Бекович" in card and "Сейтова" not in card

    # Новая записка — уже с новым именем и должностью.
    later = await _draft(signer, boss_id, [])
    assert await _confirmed(signer, later, {"kind": "send"}) == "signing"
    assert "<dt>От</dt><dd>Директор по финансам Иванова Асель</dd>" in await _sheet(signer, later)


async def test_rename_rights(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    manager, senior, staff = stand["author"], stand["boss"], stand["signer"]
    await submit_login(manager, portal_hotel.login)
    senior_id = await _member(senior, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    staff_id = await _member(staff, portal_hotel, "Дана Сотрудник")
    await stages(senior_id, [])

    assert (await _rename(senior, staff_id, "Директор")).status_code == 403
    superadmin_id, _ = await create_superadmin(portal_hotel.tenant_id, unique_login())
    refused = await _rename(manager, superadmin_id, "Директор")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "ERR-AUTH-013"
    async with platform_session_scope() as session:
        other = Tenant(slug="other-hotel", name="Другой")
        session.add(other)
        await session.flush()
        other_id = other.id
    stranger_id = await create_staff_user(unique_login(), tenant_id=other_id, role=StaffRole.STAFF)
    for blocked in (stranger_id, uuid.uuid4()):
        missing = await _rename(manager, blocked, "Директор")
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "ERR-AUTH-008"
    # Учётка и этого, и другого отеля: имя одно на оба — менеджер одного его не меняет.
    async with platform_session_scope() as session:
        session.add(
            TenantMembership(user_id=staff_id, tenant_id=other_id, role_key=StaffRole.STAFF)
        )
    shared = await _rename(manager, staff_id, "Директор")
    assert shared.status_code == 404
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == senior_id)
            .values(status=MembershipStatus.REVOKED)
        )
    assert (await _rename(manager, senior_id, "Директор")).status_code == 404
    for bad in ("   ", "x" * 256):
        assert (await _rename(manager, staff_id, bad)).status_code == 422
    assert (await _rename(manager, staff_id, "Директор", origin=False)).status_code == 403
    assert await _name(staff_id) == "Дана Сотрудник"
    assert await _name(senior_id) == "Ерлан Старший"
    assert await _journal(portal_hotel) == []
