"""Рычаги маршрута записок — только с паролем того, кто действует, и со строкой журнала
изменений (sec#44, по образцу sec#30 — `test_team_confirm_password.py`).

Имя, должность, этап подписи, «Сбросить подпись», приглашение с должностью или этапом и
«Новая ссылка» у него: без пароля и с неверным — ERR-AUTH-017 и ничего не сделано; с паролем —
действие и строка журнала от того, кто действовал. Приглашение без места в записках пароля
по-прежнему не спрашивает (его строка — `test_team_journal_lines.py`). Карточка показывает
поле пароля в каждой форме и форму под «Сбросить подпись»; журнал называет сотрудника и
«было → стало».
"""

from __future__ import annotations

import uuid

import httpx
from httpx import AsyncClient
from sqlalchemy import func, select

from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_team
from hospitality.platform.models import StaffAction, StaffActionLog, StaffInvite, StaffRole
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import team
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import _hotel
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

SAME_ORIGIN = {"origin": "https://test"}
TEAM_API = f"/staff/{HOTEL_SLUG}/api/team"
WRONG = "wrong-password!"
Journal = list[tuple[StaffAction, str | None, str | None, str | None]]


async def _post(
    client: AsyncClient, path: str, payload: dict[str, object], password: str | None
) -> httpx.Response:
    body = payload if password is None else {**payload, "password": password}
    return await client.post(f"{TEAM_API}{path}", json=body, headers=SAME_ORIGIN)


def _password_refused(response: httpx.Response) -> bool:
    error = response.json().get("error") or {}
    return response.status_code == 403 and error.get("code") == "ERR-AUTH-017"


async def _journal(tenant_id: uuid.UUID) -> Journal:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(
                select(StaffActionLog).order_by(StaffActionLog.occurred_at, StaffActionLog.id)
            )
            return [
                (row.action, row.actor_login, row.subject_name, row.subject_name_to) for row in rows
            ]


async def _invites(tenant_id: uuid.UUID) -> int:
    async with platform_session_scope() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(StaffInvite)
                .where(StaffInvite.tenant_id == tenant_id)
            )
            or 0
        )


async def _stand(portal_hotel: PortalHotel) -> uuid.UUID:
    await _hotel(portal_hotel.tenant_id)
    with tenant_context(portal_hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
        )
    return await create_staff_user(
        unique_login(),
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name="Айгуль Сапарова",
        service_keys=("reception",),
    )


async def test_member_levers_need_the_actors_password(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    tenant_id = portal_hotel.tenant_id
    staff = await _stand(portal_hotel)
    await submit_login(client, portal_hotel.login)
    levers: list[tuple[str, dict[str, object]]] = [
        ("display-name", {"display_name": "Ерлан Директор"}),
        ("job-title", {"job_title": "Генеральный директор"}),
        ("memo-stage", {"stage": 9, "required": True}),
        ("signature-reset", {}),
    ]

    for password in (None, "", WRONG):
        for path, payload in levers:
            refused = await _post(client, f"/members/{staff}/{path}", payload, password)
            assert _password_refused(refused), (path, password, refused.text)
    member = next(
        row for row in await staff_team.list_tenant_members(tenant_id) if row.user_id == staff
    )
    assert member.display_name == "Айгуль Сапарова"
    assert (member.job_title, member.memo_stage, member.memo_stage_required) == (None, None, False)
    assert await _journal(tenant_id) == []

    for path, payload in levers:
        done = await _post(client, f"/members/{staff}/{path}", payload, PASSWORD)
        assert done.status_code == 200, (path, done.text)
    by = portal_hotel.login
    assert await _journal(tenant_id) == [
        (StaffAction.MEMBER_RENAMED, by, "Айгуль Сапарова", "Ерлан Директор"),
        (StaffAction.MEMBER_JOB_TITLE_CHANGED, by, None, "Генеральный директор"),
        (StaffAction.MEMBER_MEMO_STAGE_CHANGED, by, "без этапа", "этап 9, обязательный"),
        (StaffAction.MEMBER_SIGNATURE_RESET, by, None, None),
    ]
    # Снять «обязательный» — тоже с паролем и строкой: без неё записки ушли бы без подписи.
    lowered = await _post(
        client, f"/members/{staff}/memo-stage", {"stage": 9, "required": False}, PASSWORD
    )
    assert lowered.status_code == 200
    assert (await _journal(tenant_id))[-1][2:] == ("этап 9, обязательный", "этап 9")

    changes = (await client.get(f"/staff/{HOTEL_SLUG}/changes")).text
    assert "Ерлан Директор: — → Генеральный директор" in changes
    assert "Ерлан Директор: без этапа → этап 9, обязательный" in changes
    for label in ("Изменена должность", "Изменён этап подписи", "Сброшена подпись"):
        assert label in changes


async def test_seat_invite_and_its_new_link_need_the_actors_password(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    tenant_id = portal_hotel.tenant_id
    await _stand(portal_hotel)
    await submit_login(client, portal_hotel.login)
    base: dict[str, object] = {
        "invited_name": "Дана Главбух",
        "role_key": "staff",
        "service_keys": ["reception"],
    }
    seats: list[dict[str, object]] = [
        {"memo_stage": 9, "memo_stage_required": True},
        {"job_title": "Генеральный директор"},
    ]

    for seat in seats:
        for password in (None, WRONG):
            payload = {**base, "login": unique_login(), **seat}
            assert _password_refused(await _post(client, "/invites", payload, password))
    assert await _invites(tenant_id) == 0

    issued = await _post(
        client, "/invites", {**base, "login": unique_login(), **seats[0]}, PASSWORD
    )
    assert issued.status_code == 200, issued.text
    plain = await _post(client, "/invites", {**base, "login": unique_login()}, None)
    # Без места в записках — без пароля, строка — «Приглашение сотрудника» (вторая часть sec#44).
    assert plain.status_code == 200, plain.text
    async with platform_session_scope() as session:
        seat_invite = await session.scalar(
            select(StaffInvite.id).where(
                StaffInvite.tenant_id == tenant_id, StaffInvite.memo_stage.is_not(None)
            )
        )
    reissue = f"/invites/{seat_invite}/reissue"
    assert _password_refused(await _post(client, reissue, {}, None))
    assert _password_refused(await _post(client, reissue, {}, WRONG))
    assert (await _post(client, reissue, {}, PASSWORD)).status_code == 200

    by = portal_hotel.login
    assert [row[:2] for row in await _journal(tenant_id)] == [
        (StaffAction.SEAT_INVITE_ISSUED, by),
        (StaffAction.STAFF_INVITE_ISSUED, by),
        (StaffAction.SEAT_INVITE_REISSUED, by),
    ]
    page = (await client.get(f"/staff/{HOTEL_SLUG}/team")).text
    assert team.SEAT_REISSUE_PASSWORD_HINT in page  # форма пароля под «Новой ссылкой»
    assert page.count('data-manager-invite="1"') == 1


async def test_card_and_invite_form_offer_password_fields(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _stand(portal_hotel)
    await submit_login(client, portal_hotel.login)

    page = (await client.get(f"/staff/{HOTEL_SLUG}/team")).text
    assert page.count('data-confirm-password="reset-signature"') == 1
    for hint in (
        team.NAME_PASSWORD_HINT,
        team.JOB_TITLE_PASSWORD_HINT,
        team.MEMO_STAGE_PASSWORD_HINT,
        team.SIGNATURE_RESET_PASSWORD_HINT,
    ):
        assert hint in page, hint
    assert f'data-seat-hint="{team.SEAT_INVITE_PASSWORD_HINT}"' in page


async def test_name_hint_without_memos_does_not_mention_them(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Записки у отеля выключены: подсказка у пароля в форме имени — без «маршрута записок»
    (#1700), сам пароль спрашивается по-прежнему."""
    await _hotel(portal_hotel.tenant_id, enabled=False)
    await create_staff_user(
        unique_login(),
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name="Айгуль Сапарова",
    )
    await submit_login(client, portal_hotel.login)

    page = (await client.get(f"/staff/{HOTEL_SLUG}/team")).text
    assert team.NAME_PASSWORD_HINT_NO_MEMOS in page
    assert team.NAME_PASSWORD_HINT not in page
