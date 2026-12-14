"""Короткий список «Сотрудников» и карточка поверх него (#1395).

Строка — имя, должность (нет её — уровень) и когда заходил; кнопка открывает карточку
с прежними формами и действиями. Поведение окна, поиска и «Назад» — team_list.js,
проверено в браузере (снимки PR #1401); здесь — разметка, на которую он опирается,
и флажок «Обязательный», который на телефоне раздвигал страницу вбок.
"""

from __future__ import annotations

import re
import uuid

from httpx import AsyncClient
from sqlalchemy import update

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, TenantMembership, User, UserStatus
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import create_staff_user

TEAM_PAGE = f"/staff/{HOTEL_SLUG}/team"


async def _memos_on(tenant_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
            ),
        )


async def _staff(hotel: PortalHotel, login: str, name: str, job_title: str | None) -> uuid.UUID:
    user_id = await create_staff_user(
        login, tenant_id=hotel.tenant_id, role=StaffRole.STAFF, display_name=name
    )
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == user_id)
            .values(job_title=job_title)
        )
    return user_id


def _row(page: str, user_id: uuid.UUID) -> tuple[str, str]:
    """Разметка строки списка и надпись её кнопки."""
    opener = page.index(f'data-card-open="member-{user_id}"')
    row = page[page.rindex("data-team-row", 0, opener) : opener]
    label = re.search(r">([^<]*)</button>", page[opener:])
    assert label is not None
    return row, label.group(1)


async def test_row_is_short_and_card_holds_the_rest(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _memos_on(portal_hotel.tenant_id)
    titled = await _staff(portal_hotel, "AIGU", "Айгуль Сапарова", "Старшая Горничная")
    bare = await _staff(portal_hotel, "ERLA", "Ерлан Без Должности", None)
    await submit_login(client, portal_hotel.login)

    page = (await client.get(TEAM_PAGE)).text

    row, label = _row(page, titled)
    assert 'data-search="айгуль сапарова старшая горничная aigu"' in row
    assert '<span class="team-title">Старшая Горничная</span>' in row
    assert "не заходил" in row and label == "Изменить"
    assert "data-action" not in row and "role-form" not in row  # действия — в карточке
    bare_row, _ = _row(page, bare)
    assert "<span>Сотрудник</span>" in bare_row  # нет должности — уровень
    own_row, _ = _row(page, portal_hotel.user_id)
    assert "заходил сегодня" in own_row and ">это вы<" in own_row
    card = page[page.index(f'id="member-{titled}"') :]
    assert card.index("data-card hidden") < card.index('data-action="deactivate"')
    assert "data-team-search" in page and "Никого не нашли" in page


async def test_row_without_actions_opens_card_to_read(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    gone = await _staff(portal_hotel, "GONE", "Отключённый Сотрудник", None)
    async with platform_session_scope() as session:
        await session.execute(
            update(User).where(User.id == gone).values(status=UserStatus.DEACTIVATED)
        )
    await submit_login(client, portal_hotel.login)

    row, label = _row((await client.get(TEAM_PAGE)).text, gone)

    assert label == "Открыть"
    assert "отключён" in row


async def test_required_stage_box_wraps_on_phone(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Подпись чипа не переносится: «Обязательный — сам добавляется в каждую записку»
    шире экрана 360–390 px и раздвигала страницу. Флажок — `.check`, как «Запомнить меня»;
    так же — «Руководство» у старшего (#1394), его подпись ещё длиннее."""
    await _memos_on(portal_hotel.tenant_id)
    await _staff(portal_hotel, "AIGU", "Айгуль Сапарова", None)
    await create_staff_user(
        "GULN", tenant_id=portal_hotel.tenant_id, role=StaffRole.SENIOR, display_name="Гульнара"
    )
    await submit_login(client, portal_hotel.login)

    page = (await client.get(TEAM_PAGE)).text

    assert '<label class="check"><input type="checkbox" name="memo_stage_required">' in page
    assert '<label class="check"><input type="checkbox" name="required">' in page
    assert '<label class="check"><input type="checkbox" name="leadership">' in page
    assert not re.search(
        r'class="chip"><input type="checkbox" name="((memo_stage_)?required|leadership)"', page
    )
