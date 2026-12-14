"""Хранитель архива записок в «Сотрудниках» (spec 0088 §3; #1214): назначает и снимает
только суперадмин, менеджер видит пометку и получает пуш, а пароль хранителю не сбрасывает.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from httpx import AsyncClient, Response

from hospitality.platform.models import StaffRole
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_memo_archive import set_memo_archive_keeper
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal import team
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (
    HOME,
    SAME_ORIGIN,
    RecordingPush,
    _hotel,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

TEAM = f"{HOME}/team"


async def test_superadmin_appoints_and_the_manager_sees(
    stand: dict[str, AsyncClient],
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
) -> None:
    """Назначает и снимает только суперадмин; менеджер видит пометку, получает пуш, а
    «Сбросить пароль» у хранителя ему закрыт — и кнопкой, и запросом."""
    await _hotel(portal_hotel.tenant_id)
    phone = await _phone(portal_hotel.tenant_id, portal_hotel.user_id)
    ids = [
        await create_staff_user(
            unique_login(), tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, display_name=n
        )
        for n in ("Первый Хранитель", "Второй Хранитель", "Третий Лишний")
    ]
    manager, superadmin = stand["boss"], client
    await submit_login(manager, portal_hotel.login)
    superadmin_id = await _superadmin_session(superadmin, portal_hotel)

    async def put(who: AsyncClient, user_id: uuid.UUID, keeper: bool) -> Response:
        return await who.post(
            f"{HOME}/api/team/members/{user_id}/archive-keeper",
            json={"keeper": keeper},
            headers=SAME_ORIGIN,
        )

    refused = await put(manager, ids[0], True)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "ERR-AUTH-003"
    assert team.KEEPER_SET not in (await manager.get(TEAM)).text
    page = (await superadmin.get(TEAM)).text
    assert page.count('data-action="keeper-set"') == 4  # трое и менеджер, себя суперадмин — нет
    assert team.KEEPER_SET_CONFIRM.format(name="Первый Хранитель") in page
    resettable = (await manager.get(TEAM)).text.count('data-action="reset-password"')
    assert resettable == 3

    assert (await put(superadmin, ids[0], True)).status_code == 200
    [push] = _pushes(fake_push, phone)
    assert push["body"] == texts.PUSH_KEEPER and "Первый" not in str(push)
    assert push["url"] == TEAM
    assert (await put(superadmin, ids[0], True)).status_code == 200
    assert len(_pushes(fake_push, phone)) == 1  # повтор — не смена
    assert (await put(superadmin, ids[1], True)).status_code == 200
    third = await put(superadmin, ids[2], True)
    assert third.status_code == 409 and third.json()["error"]["code"] == "ERR-AUTH-021"

    seen = (await manager.get(TEAM)).text
    assert seen.count(team.KEEPER_NOTE) == 2
    assert seen.count('data-action="reset-password"') == 1
    reset = f"{HOME}/api/team/members/{ids[0]}/password-reset"
    confirmed = {"password": PASSWORD}
    denied = await manager.post(reset, json=confirmed, headers=SAME_ORIGIN)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "ERR-AUTH-003"
    assert (await superadmin.post(reset, json=confirmed, headers=SAME_ORIGIN)).status_code == 200
    assert "Назначен хранитель архива записок" in (await manager.get(f"{HOME}/changes")).text

    # Раздел выключен — назначить нельзя, снять можно; сам суперадмин хранителем не станет.
    assert (await put(superadmin, superadmin_id, True)).status_code == 409
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await put(superadmin, ids[2], True)).status_code == 404
    assert (await put(superadmin, ids[0], False)).status_code == 200
    actor = StaffActor(user_id=superadmin_id, display_name="Основатель", login="SUPR")
    assert not await set_memo_archive_keeper(
        ids[0], portal_hotel.tenant_id, keeper=False, actor=actor
    )
