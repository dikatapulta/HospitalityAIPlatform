"""Остальные действия менеджера в «Сотрудниках» и «Шаблонах записок» — без пароля, но со
строкой журнала изменений от того, кто действовал (sec#44, вторая часть; рычаги под паролем —
`test_team_memo_levers.py`).

Уровень и службы, согласия на ИИ — «Что» `Имя: было → стало`; повтор того же — без строки;
назначение менеджером — прежней строкой «Назначен менеджер», без второй. Приглашение без места
в записках (одно и списком), его «Новая ссылка», отзыв, шаблоны записок и логотип — строка
без «Что»; повторный отзыв и «Убрать» без логотипа строки не пишут.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffAction, StaffInvite
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import changes as changes_page
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import _hotel
from hospitality.staff_portal.tests.test_team_memo_levers import (
    SAME_ORIGIN,
    TEAM_API,
    _journal,
    _post,
    _stand,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png
from tests.test_staff_auth import PASSWORD, unique_login

MEMOS_API = f"/staff/{HOTEL_SLUG}/api/memos"


async def test_access_and_ai_consents_write_was_and_now(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    tenant_id = portal_hotel.tenant_id
    staff = await _stand(portal_hotel)
    with tenant_context(tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="housekeeping", name="Уборка")
        )
    await submit_login(client, portal_hotel.login)
    access: dict[str, object] = {
        "role_key": "senior",
        "service_keys": ["reception", "housekeeping"],
    }
    # Записки включены — у отеля одна галочка «Идеи и «Оформить»»; её и снимаем, прочие
    # отметки учётки набор не трогает (spec 0082 §2.2).
    consents: dict[str, object] = {"recipients": []}

    for _ in range(2):  # повтор того же — не операция, строки нет
        assert (await _post(client, f"/members/{staff}/access", access, None)).status_code == 200
        assert (
            await _post(client, f"/members/{staff}/ai-consent", consents, None)
        ).status_code == 200

    by = portal_hotel.login
    assert await _journal(tenant_id) == [
        (
            StaffAction.MEMBER_ACCESS_CHANGED,
            by,
            "Сотрудник (Ресепшен)",
            "Старший службы (Уборка, Ресепшен)",
        ),
        (
            StaffAction.MEMBER_AI_CONSENTS_CHANGED,
            by,
            "Наставник — OpenAI, Идеи и «Оформить» — Anthropic, "
            "Ответы клиентам («Продажи») — Anthropic, Помощник — Anthropic, "
            "Голос в «Наставнике», Ответы на отзывы — Anthropic",
            "Наставник — OpenAI, Ответы клиентам («Продажи») — Anthropic, "
            "Помощник — Anthropic, Голос в «Наставнике», Ответы на отзывы — Anthropic",
        ),
    ]
    made = await _post(client, f"/members/{staff}/access", {"role_key": "manager"}, PASSWORD)
    assert made.status_code == 200, made.text
    assert [row[0] for row in await _journal(tenant_id)][2:] == [StaffAction.MEMBER_MADE_MANAGER]

    changes = (await client.get(f"/staff/{HOTEL_SLUG}/changes")).text
    assert "Айгуль Сапарова: Сотрудник (Ресепшен) → Старший службы (Уборка, Ресепшен)" in changes
    assert "Айгуль Сапарова: Наставник — OpenAI, Идеи и «Оформить» — Anthropic," in changes
    for label in ("Изменены уровень и службы", "Изменены согласия на ИИ"):
        assert label in changes
    assert changes_page.consents_label([]) == "нет"


async def test_invites_without_seat_their_new_link_and_revoke_write_lines(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    tenant_id = portal_hotel.tenant_id
    await _stand(portal_hotel)
    await submit_login(client, portal_hotel.login)
    single = {"invited_name": "Дана Новая", "role_key": "staff", "service_keys": ["reception"]}
    assert (
        await _post(client, "/invites", {**single, "login": unique_login()}, None)
    ).status_code == 200
    batch = await client.post(
        f"{TEAM_API}/invites/batch",
        json={
            "role_key": "senior",
            "service_keys": ["reception"],
            "rows": [
                {"invited_name": "Асель Первая", "login": unique_login()},
                {"invited_name": "Болат Второй", "login": unique_login()},
            ],
        },
        headers=SAME_ORIGIN,
    )
    assert batch.status_code == 200, batch.text
    invite_id = await _invite_id(tenant_id, "Дана Новая")

    assert (await _post(client, f"/invites/{invite_id}/reissue", {}, None)).status_code == 200
    for _ in range(2):  # второй отзыв — не операция, строки нет
        assert (await _post(client, f"/invites/{invite_id}/revoke", {}, None)).status_code == 200

    by = portal_hotel.login
    assert await _journal(tenant_id) == [
        (StaffAction.STAFF_INVITE_ISSUED, by, None, None),
        (StaffAction.STAFF_INVITE_ISSUED, by, None, None),
        (StaffAction.STAFF_INVITE_ISSUED, by, None, None),
        (StaffAction.STAFF_INVITE_REISSUED, by, None, None),
        (StaffAction.INVITE_REVOKED, by, None, None),
    ]
    changes = (await client.get(f"/staff/{HOTEL_SLUG}/changes")).text
    for label in (
        "Приглашение сотрудника",
        "Новая ссылка приглашения сотрудника",
        "Отозвано приглашение",
    ):
        assert label in changes


@pytest.mark.usefixtures("fake_file_storage")
async def test_memo_templates_and_logo_write_lines(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)
    remove = f"{MEMOS_API}/logo/remove"

    saved = await client.post(
        f"{MEMOS_API}/templates",
        json={"templates": [{"title": "Отпуск", "body": "Прошу предоставить отпуск."}]},
        headers=SAME_ORIGIN,
    )
    assert saved.status_code == 200, saved.text
    assert (await client.post(remove, json={}, headers=SAME_ORIGIN)).status_code == 200
    uploaded = await client.post(
        f"{MEMOS_API}/logo",
        files={"logo": ("logo.png", make_png(), "image/png")},
        headers=SAME_ORIGIN,
    )
    assert uploaded.status_code == 200, uploaded.text
    assert (await client.post(remove, json={}, headers=SAME_ORIGIN)).status_code == 200

    by = portal_hotel.login
    assert await _journal(portal_hotel.tenant_id) == [
        (StaffAction.MEMO_TEMPLATES_SAVED, by, None, None),
        (StaffAction.MEMO_LOGO_CHANGED, by, None, None),
        (StaffAction.MEMO_LOGO_CHANGED, by, None, None),
    ]


async def _invite_id(tenant_id: uuid.UUID, invited_name: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        found = await session.scalar(
            select(StaffInvite.id).where(
                StaffInvite.tenant_id == tenant_id, StaffInvite.invited_name == invited_name
            )
        )
    assert found is not None
    return found
