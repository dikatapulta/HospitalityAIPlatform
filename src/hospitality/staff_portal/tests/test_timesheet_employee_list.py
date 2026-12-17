"""«Загрузить список из Excel» в кабинете (spec 0096 §6–7; #1477): ведущий табель загружает
выгрузку 1С — через настоящий адаптер `onec_xlsx` и песочницу; смотрящему — 403 до чтения
тела, без отметки — 404, без Origin — 403; файл не разобран — ERR-TIMESHEET-005 со строкой."""

# ruff: noqa: F811

from __future__ import annotations

from httpx import AsyncClient

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.models import StaffRole
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_timesheet_pages import (
    API,
    SAME_ORIGIN,
    WORKERS,
    _grant,
    _hotel,
    _member,
)

LIST = f"{API}/employee-list"
ROSTER = (
    "Список сотрудников\n"
    "Таб. №;Сотрудник;Должность;Подразделение;ИИН\n"
    "0000-00017;Абаев Ерлан;Повар;Кухня;900101300123\n"
    "0000-00018;Сериккызы Айгерим;;Хозяйственная служба;900101400123\n"
).encode()


async def _upload(client: AsyncClient, content: bytes, **headers: str) -> tuple[int, object]:
    response = await client.post(
        LIST,
        files={"file": ("Сотрудники.csv", content, "text/csv")},
        headers=headers or SAME_ORIGIN,
    )
    return response.status_code, response.json()


async def test_keeper_loads_list_from_1c_others_cannot(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая")
    await _grant(portal_hotel.tenant_id, keeper_id, TimesheetAccess.KEEPER)
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Бухгалтер")
    await _grant(portal_hotel.tenant_id, viewer_id, TimesheetAccess.VIEWER)
    with tenant_context(portal_hotel.tenant_id):
        await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number="0000-00017", full_name="Абаев Е.", department="Ресторан"
            )
        )
    await submit_login(client, keeper_login)
    await submit_login(second_client, viewer_login)

    page = (await client.get(WORKERS)).text
    assert "Загрузить список из Excel" in page and 'data-path="/employee-list"' in page
    assert "Загрузить список из Excel" not in (await second_client.get(WORKERS)).text

    assert await _upload(client, ROSTER) == (
        200,
        {"in_file": 2, "added": 1, "updated": 1, "unchanged": 0},
    )
    with tenant_context(portal_hotel.tenant_id):
        cards = {
            e.personnel_number: (e.full_name, e.position, e.department)
            for e in await timesheet_api.list_employees()
        }
    assert cards == {
        "0000-00017": ("Абаев Ерлан", "Повар", "Кухня"),
        "0000-00018": ("Сериккызы Айгерим", None, "Хозяйственная служба"),
    }

    status, body = await _upload(second_client, ROSTER)
    assert status == 403
    status, _ = await _upload(client, ROSTER, origin="https://evil.example")
    assert status == 403


async def test_unreadable_list_names_the_row_without_content(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая")
    await _grant(portal_hotel.tenant_id, keeper_id, TimesheetAccess.KEEPER)
    await submit_login(client, keeper_login)

    broken = "Табельный номер;ФИО\n00017;Абаев Ерлан\n00099;\n".encode()
    status, body = await _upload(client, broken)
    assert status == 422
    assert isinstance(body, dict)
    assert body["error"]["code"] == "ERR-TIMESHEET-005"
    assert body["error"]["details"] == [{"problem": "value", "line": 3}]
    assert "00099" not in str(body)
    with tenant_context(portal_hotel.tenant_id):
        assert await timesheet_api.list_employees() == []


async def test_section_off_or_no_mark_is_404(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)  # менеджер без отметки
    status, _ = await _upload(client, ROSTER)
    assert status == 404
