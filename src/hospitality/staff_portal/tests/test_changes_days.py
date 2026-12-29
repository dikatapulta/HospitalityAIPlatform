"""«Журнал изменений» плотно (#1684): семь дней ссылками с числом записей под
фильтрами страницы, строки по часам, строка в фокусе. Граница старшего у чисел —
`test_senior_scope.py`, остальное о странице — `test_changes.py`."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

from httpx import AsyncClient

from hospitality.platform.models import StaffAction, StaffRole
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor
from hospitality.shared.db import utc_now
from hospitality.staff_portal import changes
from hospitality.staff_portal.tests.conftest import PortalHotel, store_hotel_config, submit_login
from hospitality.staff_portal.tests.test_changes import CHANGES_PAGE, _seed
from tests.test_staff_auth import create_staff_user, unique_login

# Плашка дня: ссылка, отметка aria-current и число записей.
_PLATE = re.compile(
    r'<a href="([^"]*/changes\?day=[^"]*)"(?: aria-current="(\w+)")?>.*?<small>(\d+)</small>', re.S
)


def _plates(page: str) -> list[tuple[str, str, int]]:
    return [(href, current, int(count)) for href, current, count in _PLATE.findall(page)]


def test_strip_keeps_the_last_week_while_its_day_is_chosen() -> None:
    """Нажатие на день полосы её не сдвигает; день старше недели — посередине."""
    today = date(2026, 12, 23)
    week = [today - timedelta(days=back) for back in range(6, -1, -1)]
    assert changes.strip_days(today, today) == week
    assert changes.strip_days(today - timedelta(days=6), today) == week
    older = date(2026, 12, 1)
    assert changes.strip_days(older, today) == [
        older + timedelta(days=shift) for shift in range(-3, 4)
    ]
    future = date(2026, 12, 30)
    assert changes.strip_days(future, today) == [
        future - timedelta(days=back) for back in range(6, -1, -1)
    ]


async def test_day_plates_count_rows_of_hotel_days_under_page_filters(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Число у дня — сутки отеля (Алматы, UTC+5) с фильтрами страницы; ссылка дня
    фильтры сохраняет и ведёт на первую страницу; час — свой <tbody>."""
    await store_hotel_config(portal_hotel.tenant_id)
    manager = StaffActor(user_id=portal_hotel.user_id, display_name="M", login=portal_hotel.login)
    other_login = unique_login()
    other = StaffActor(
        user_id=await create_staff_user(
            other_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF
        ),
        display_name="O",
        login=other_login,
    )
    check_in = StaffActionRecord(action=StaffAction.STAY_CHECKED_IN, room_number="305")
    extended = StaffActionRecord(action=StaffAction.STAY_EXTENDED, room_number="412", nights=2)
    # 18:30 UTC 15.10 = 23:30 15.10 по Алматы; дальше — 00:30, 09:10 и 09:40 16.10.
    evening = datetime(2026, 10, 15, 18, 30, tzinfo=UTC)
    await _seed(portal_hotel.tenant_id, manager, check_in, evening)
    await _seed(portal_hotel.tenant_id, other, extended, evening + timedelta(hours=1))
    await _seed(portal_hotel.tenant_id, other, extended, evening + timedelta(hours=9, minutes=40))
    await _seed(
        portal_hotel.tenant_id, manager, check_in, evening + timedelta(hours=10, minutes=10)
    )
    await submit_login(client, portal_hotel.login)

    page = (await client.get(CHANGES_PAGE, params={"day": "2026-10-16"})).text
    plates = _plates(page)
    assert [href.rsplit("=", 1)[-1] for href, _, _ in plates] == [
        f"2026-10-{day}" for day in range(13, 20)
    ]
    assert [count for _, _, count in plates] == [0, 0, 1, 3, 0, 0, 0]
    assert [current for _, current, _ in plates] == ["", "", "", "page", "", "", ""]
    assert '<p class="changes-total">3 записи</p>' in page
    assert page.count("<tbody>") == 2  # 00:30 и час 09:10–09:40
    assert page.count('<tr tabindex="0"><td>') == 3

    by_other = (
        await client.get(
            CHANGES_PAGE, params={"day": "2026-10-16", "login": other_login, "offset": "200"}
        )
    ).text
    plates = _plates(by_other)
    assert [count for _, _, count in plates] == [0, 0, 0, 2, 0, 0, 0]
    assert all(href.endswith(f"&amp;login={other_login}") for href, _, _ in plates)
    assert all("offset" not in href for href, _, _ in plates)
    assert '<p class="changes-total">2 записи</p>' in by_other

    nights = (
        await client.get(
            CHANGES_PAGE, params={"day": "2026-10-15", "action": StaffAction.STAY_EXTENDED.value}
        )
    ).text
    assert [count for _, _, count in _plates(nights)][2:5] == [0, 0, 2]
    assert '<p class="changes-total">0 записей</p>' in nights
    assert "За этот день записей нет" in nights


async def test_today_plate_says_today_and_is_chosen_by_default(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await store_hotel_config(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)
    page = (await client.get(CHANGES_PAGE)).text
    plates = _plates(page)
    assert len(plates) == changes.STRIP_DAYS
    assert plates[-1][1] == "page"
    assert '<span class="changes-day-today">сегодня</span>' in page
    assert page.count("changes-day-today") == 1
    assert utc_now().date() - timedelta(days=2) <= date.fromisoformat(plates[-1][0][-10:])
