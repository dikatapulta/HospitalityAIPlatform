"""Номер в терминале на экранах «Табеля» (#1597): у отеля это бывает ИИН работника.

Длинный номер на экране — последними четырьмя знаками; целиком его видит только ведущий табель
в «Номерах терминала без работника» — по нему он находит человека. Номер теста выдуман и не
ИИН (щит публичности ИИН ловит).
"""

# ruff: noqa: F811

from __future__ import annotations

from datetime import timedelta

from httpx import AsyncClient

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.models import StaffRole
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.db import utc_now
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_timesheet_files import RECONCILE, _csv, _keeper, _upload
from hospitality.staff_portal.tests.test_timesheet_pages import (
    API,
    WORKERS,
    TerminalJournal,
    _grant,
    _member,
    _post,
)
from hospitality.staff_portal.timesheet_views import shown_clock_number
from tests.conftest import fake_time_clock  # noqa: F401  (фикстура для pytest)

NUMBER = "000000000017"
MASKED = "••••0017"


def test_short_number_is_shown_as_is_and_long_by_last_four() -> None:
    assert [shown_clock_number(n) for n in ("17", "123456", "1234567", NUMBER)] == [
        "17",
        "123456",
        "••••4567",
        MASKED,
    ]


async def test_only_the_keeper_sees_the_whole_number_and_only_while_matching(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_time_clock: TerminalJournal,
) -> None:
    keeper, viewer = client, second_client
    await _keeper(keeper, portal_hotel)
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Смотрящий")
    await _grant(portal_hotel.tenant_id, viewer_id, TimesheetAccess.VIEWER)
    await submit_login(viewer, viewer_login)
    start = utc_now() - timedelta(hours=3)
    fake_time_clock.publish(
        portal_hotel.tenant_id, [ClockPunch("door", NUMBER, start, ClockDirection.IN)]
    )
    await timesheet_api.sync_punches()

    assert f"Номер {NUMBER} — 1 отметка с" in (await keeper.get(WORKERS)).text
    page = (await viewer.get(WORKERS)).text
    assert f"Номер {MASKED} — 1 отметка с" in page and NUMBER not in page

    employee = {"personnel_number": "000017", "full_name": "Абаев Ерлан"}
    assert (await _post(keeper, f"{API}/employees", employee))[0] == 200
    with tenant_context(portal_hotel.tenant_id):
        [added] = await timesheet_api.list_employees()
    mapping = {"clock_user_id": NUMBER, "employee_id": str(added.id)}
    assert (await _post(keeper, f"{API}/clock-ids", mapping))[0] == 200

    page = (await keeper.get(WORKERS)).text
    assert f"<td>{MASKED}</td>" in page and f"<span>{MASKED}</span>" in page
    assert f'data-unmap="{NUMBER}"' in page  # «Отвязать» шлёт номер целиком
    page = (await viewer.get(WORKERS)).text
    assert f"<td>{MASKED}</td>" in page and NUMBER not in page

    later = start + timedelta(hours=1)
    status, html = await _upload(keeper, "/reconcile/clock", _csv((NUMBER, later)))
    assert status == 200 and MASKED in html and NUMBER not in html
    assert "«Transaction»" in (await keeper.get(RECONCILE)).text
