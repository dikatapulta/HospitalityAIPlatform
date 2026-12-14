"""Записка суперадмина называет автора, а не «Бывший сотрудник» (spec 0077 §8, sec#35).

Суперадмин вправе писать записки (RBAC.md), но справочник имён кабинета его прежде
исключал: реестр, ответ на вопрос и «Просмотры» называли его ушедшим. Теперь он в
справочнике с уровнем «Суперадмин» — и по-прежнему не выбирается получателем.
"""

# ruff: noqa: F811 — фикстуры `test_memos_screens` импортом, параметр зовётся так же

from __future__ import annotations

from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.staff_portal.memos_people import GONE_NAME
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    STROKES,
    TITLE,
    _confirmed,
    _draft,
    _hotel,
    _member,
    app,  # noqa: F401
    shared_redis,  # noqa: F401
    stand,  # noqa: F401
)
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session

SUPERADMIN_NAME = "Основатель"  # `tests.test_staff_superadmin.create_superadmin`


async def test_superadmin_author_is_named_and_not_offered(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    boss = stand["boss"]
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    admin = stand["author"]
    admin_id = await _superadmin_session(admin, portal_hotel)
    sample = await admin.post(
        f"{API}/signature/sample", json={"strokes": STROKES}, headers=SAME_ORIGIN
    )
    assert sample.status_code == 200, sample.text
    memo_id = await _draft(admin, boss_id, [])
    assert await _confirmed(admin, memo_id, {"kind": "send"}) == "signing"

    listed = (await boss.get(MEMOS)).text
    assert TITLE in listed and SUPERADMIN_NAME in listed and GONE_NAME not in listed
    card = (await boss.get(f"{MEMOS}/{memo_id}")).text
    assert SUPERADMIN_NAME in card and GONE_NAME not in card
    # Получателем суперадмин не предлагается — форма новой записки его не знает.
    form = (await boss.get(f"{MEMOS}/new")).text
    assert str(admin_id) not in form and SUPERADMIN_NAME not in form
