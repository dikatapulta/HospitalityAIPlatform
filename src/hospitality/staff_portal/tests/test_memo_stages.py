"""Этап подписи записок в «Сотрудниках» и список «Получатели» черновика (spec 0077 §3.0–3.1,
§12; #1278): ставит менеджер и только при включённых записках; суперадмину и чужому
отелю — отказ; обязательный стоит в черновике отмеченным и сам встаёт в маршрут."""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from httpx import AsyncClient, Response
from sqlalchemy import select

from hospitality.platform.models import StaffRole, Tenant, TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal import team
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    HOME,
    MEMOS,
    SAME_ORIGIN,
    TITLE,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

TEAM = f"{HOME}/team"


async def _set_stage(
    client: AsyncClient, user_id: uuid.UUID, stage: int | None, *, required: bool = False
) -> Response:
    return await client.post(
        f"{HOME}/api/team/members/{user_id}/memo-stage",
        json={"stage": stage, "required": required, "password": PASSWORD},
        headers=SAME_ORIGIN,
    )


async def _stored(user_id: uuid.UUID) -> tuple[int | None, bool]:
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(TenantMembership.memo_stage, TenantMembership.memo_stage_required).where(
                    TenantMembership.user_id == user_id
                )
            )
        ).one()
    return row[0], row[1]


async def test_manager_sets_stage_and_draft_shows_it(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    author, manager = stand["author"], stand["boss"]
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    deputy_id = await _member(stand["signer"], portal_hotel, "Дана Заместитель")
    await submit_login(manager, portal_hotel.login)
    boss_id = portal_hotel.user_id

    assert (await _set_stage(manager, deputy_id, 1)).status_code == 200
    assert (await _set_stage(manager, boss_id, 3, required=True)).status_code == 200  # себе — можно
    assert await _stored(boss_id) == (3, True)
    page = (await manager.get(TEAM)).text
    assert "этап 3, обязательный" in page and "этап 1" in page
    assert team.MEMO_STAGE_HINT in page and "data-memo-stage-form" in page

    title = await manager.post(
        f"{HOME}/api/team/members/{deputy_id}/job-title",
        json={"job_title": "Начальник приёмной", "password": PASSWORD},
        headers=SAME_ORIGIN,
    )
    assert title.status_code == 200, title.text

    form = (await author.get(f"{MEMOS}/new")).text
    recipient = texts.RECIPIENT_TEXTS
    assert "Этап 1" in form and "Этап 3" in form and recipient["required"] in form
    assert form.count(" disabled>") == 1  # обязательный не снять
    assert form.count("data-person-required") == 1  # и плашка у него без «Убрать»
    # Поиск по должности или имени (#1368): поле, подсказка, у каждой строки — данные для
    # поиска строчными, «ё» как «е»; должность — основной строкой, имя — под ней.
    assert f'placeholder="{recipient["search"]}"' in form and recipient["hint"] in form
    assert recipient["none"] in form and "data-people-chips" in form
    assert form.count('data-search="') == 2
    assert 'data-search="начальник приемной дана заместитель"' in form
    assert "<span data-person-main>Начальник приёмной</span>" in form
    assert 'class="memo-signer-sub" data-person-sub>Дана Заместитель</small>' in form
    assert "memo_people_search.js?v=" in form and "memo_picker.js?v=" in form
    created = await author.post(
        f"{API}/drafts",
        json={"title": TITLE, "body": "Текст.", "recipient_ids": [str(deputy_id)]},
        headers=SAME_ORIGIN,
    )
    assert created.status_code == 200, created.text
    card = (await author.get(f"{MEMOS}/{created.json()['id']}")).text
    assert "Этап 1" in card and "Этап 3" in card  # обязательный встал сам

    # Снять этап — снимается и «обязательный»; автор без этапа получателем не бывает.
    assert (await _set_stage(manager, boss_id, None, required=True)).status_code == 200
    assert await _stored(boss_id) == (None, False)
    refused = await author.post(
        f"{API}/drafts",
        json={"title": TITLE, "body": "Текст.", "recipient_ids": [str(author_id)]},
        headers=SAME_ORIGIN,
    )
    assert refused.status_code == 422


async def test_stage_rights(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    manager, senior = stand["author"], stand["boss"]
    await submit_login(manager, portal_hotel.login)
    senior_id = await _member(senior, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)

    assert (await _set_stage(senior, senior_id, 1)).status_code == 403
    for bad in (0, 10):
        assert (await _set_stage(manager, senior_id, bad)).status_code == 422
    superadmin_id, _ = await create_superadmin(portal_hotel.tenant_id, unique_login())
    refused = await _set_stage(manager, superadmin_id, 1)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "ERR-AUTH-013"
    async with platform_session_scope() as session:
        other = Tenant(slug="other-hotel", name="Другой")
        session.add(other)
        await session.flush()
        other_id = other.id
    stranger_id = await create_staff_user(unique_login(), tenant_id=other_id, role=StaffRole.STAFF)
    missing = await _set_stage(manager, stranger_id, 1)
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "ERR-AUTH-008"
    no_origin = await manager.post(
        f"{HOME}/api/team/members/{senior_id}/memo-stage", json={"stage": 1, "required": False}
    )
    assert no_origin.status_code == 403
    assert await _stored(senior_id) == (None, False)

    # Записки выключены — ни поля, ни действия.
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert "data-memo-stage-form" not in (await manager.get(TEAM)).text
    assert (await _set_stage(manager, senior_id, 1)).status_code == 404
