"""«Табель» в кабинете (spec 0096 §6, §8; #1477): кто видит раздел, кто правит, и путь
ведущего табель — работник, график с даты, номер терминала без работника; файл месяца для 1С
(§7, #1478) — ведущему и смотрящему с вкладки «Табель».

Раздел открывает только отметка доступа: менеджер и суперадмин без неё — 404, смотрящий
видит без кнопок и получает 403 на действие. Отметку ставит суперадмин в «Сотрудниках».
"""

# ruff: noqa: F811

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import AsyncIterator, Iterable
from datetime import timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_timesheet_access import set_timesheet_access
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch, TimeClockPort
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import timesheet, timesheet_views
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import fake_time_clock  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

HOME = f"/staff/{HOTEL_SLUG}"
WORKERS = f"{HOME}/timesheet/workers"
SCHEDULES = f"{HOME}/timesheet/schedules"
API = f"{HOME}/api/timesheet"
EXPORT = f"{HOME}/timesheet/export"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SAME_ORIGIN = {"origin": "https://test"}
ZONE = ZoneInfo("Asia/Almaty")
WEEKDAY_SHIFT = {"start": "09:00", "end": "18:00", "break_minutes": 60}


class TerminalJournal(TimeClockPort, Protocol):
    """Fake-источник в порту (`tests/conftest.fake_time_clock`): адаптер кабинету недоступен
    (контракт import-linter), тесту нужен `publish` — «терминал записал отметки»."""

    def publish(self, tenant_id: uuid.UUID, punches: Iterable[ClockPunch]) -> None: ...


@pytest.fixture
async def third_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="https://test") as c:
        yield c


async def _hotel(tenant_id: uuid.UUID, *, enabled: bool = True) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                timesheet_enabled=enabled,
            ),
        )


async def _member(tenant_id: uuid.UUID, role: StaffRole, name: str) -> tuple[uuid.UUID, str]:
    login = unique_login()
    user_id = await create_staff_user(login, tenant_id=tenant_id, role=role, display_name=name)
    return user_id, login


async def _grant(tenant_id: uuid.UUID, user_id: uuid.UUID, access: TimesheetAccess) -> None:
    superadmin_id, _ = await create_superadmin(tenant_id, unique_login())
    actor = StaffActor(user_id=superadmin_id, display_name="Основатель", login=None)
    await set_timesheet_access(user_id, tenant_id, access=access, actor=actor)


async def _post(client: AsyncClient, path: str, payload: object) -> tuple[int, str | None]:
    response = await client.post(path, json=payload, headers=SAME_ORIGIN)
    error = response.json().get("error") if response.status_code >= 400 else None
    return response.status_code, error["code"] if error else None


async def test_only_the_mark_opens_the_section_and_only_superadmin_sets_it(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(
        portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая Табель"
    )
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.SENIOR, "Смотрящий")
    superadmin, keeper, manager = client, second_client, third_client
    superadmin_id = await _superadmin_session(superadmin, portal_hotel)
    await submit_login(manager, portal_hotel.login)

    # Уровень прав не даёт: менеджер без отметки раздела не видит, суперадмин — тоже.
    assert (await manager.get(WORKERS)).status_code == 404
    assert f'href="{HOME}/timesheet"' not in (await manager.get(HOME)).text
    assert (await superadmin.get(WORKERS)).status_code == 404

    access = f"{HOME}/api/team/members/{{}}/timesheet-access"
    team_page = (await superadmin.get(f"{HOME}/team")).text
    assert timesheet.TEAM_SET_KEEPER in team_page
    assert timesheet.TEAM_SET_KEEPER not in (await manager.get(f"{HOME}/team")).text
    assert await _post(manager, access.format(keeper_id), {"access": "keeper"}) == (
        403,
        "ERR-AUTH-003",
    )
    assert await _post(superadmin, access.format(superadmin_id), {"access": "keeper"}) == (
        409,
        "ERR-AUTH-011",
    )
    assert (await _post(superadmin, access.format(keeper_id), {"access": "keeper"}))[0] == 200
    assert (await _post(superadmin, access.format(viewer_id), {"access": "viewer"}))[0] == 200
    seen = (await manager.get(f"{HOME}/team")).text
    assert "ведёт табель" in seen and "смотрит табель" in seen

    await submit_login(keeper, keeper_login)
    month_page = await keeper.get(f"{HOME}/timesheet")
    assert month_page.status_code == 200 and "Требует внимания" in month_page.text
    page = (await keeper.get(WORKERS)).text
    assert "Добавить работника" in page and f'href="{HOME}/timesheet"' in page

    # Смотрящий видит без кнопок, править не может.
    await keeper.post("/staff/logout")
    await submit_login(keeper, viewer_login)
    page = (await keeper.get(SCHEDULES)).text
    assert "Графиков пока нет" in page and "Создать график" not in page
    employee = {"personnel_number": "000001", "full_name": "Абаев Ерлан"}
    assert await _post(keeper, f"{API}/employees", employee) == (403, "ERR-AUTH-003")

    # Снятая отметка закрывает раздел следующим же запросом; выключенный раздел — 404 всем,
    # дать доступ нельзя, снять можно.
    assert (await _post(superadmin, access.format(viewer_id), {"access": None}))[0] == 200
    assert (await keeper.get(WORKERS)).status_code == 404
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await _post(superadmin, access.format(viewer_id), {"access": "viewer"}))[0] == 404
    assert (await _post(superadmin, access.format(keeper_id), {"access": None}))[0] == 200


async def test_keeper_adds_workers_schedules_and_maps_terminal_numbers(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_time_clock: TerminalJournal,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая")
    await _grant(portal_hotel.tenant_id, keeper_id, TimesheetAccess.KEEPER)
    await submit_login(client, keeper_login)
    today = utc_now().astimezone(ZONE).date()

    employee = {"personnel_number": "000017", "full_name": "Абаев Ерлан", "position": "Повар"}
    assert (await _post(client, f"{API}/employees", employee))[0] == 200
    assert await _post(client, f"{API}/employees", employee) == (409, "ERR-TIMESHEET-006")
    with tenant_context(portal_hotel.tenant_id):
        [added] = await timesheet_api.list_employees()

    weekly = {"name": "Пятидневка", "kind": "weekly", "days": [WEEKDAY_SHIFT] * 5 + [None] * 2}
    assert (await _post(client, f"{API}/schedules", weekly))[0] == 200
    broken = {"name": "Один день", "kind": "cycle", "days": [WEEKDAY_SHIFT]}
    assert await _post(client, f"{API}/schedules", broken) == (422, "ERR-PLATFORM-002")
    with tenant_context(portal_hotel.tenant_id):
        [schedule] = await timesheet_api.list_schedules()
    assignment = {
        "employee_id": str(added.id),
        "schedule_id": str(schedule.id),
        "valid_from": today.isoformat(),
    }
    assert (await _post(client, f"{API}/assignments", assignment))[0] == 200
    schedules_page = (await client.get(SCHEDULES)).text
    assert "Пн 09:00–18:00, перерыв 60 мин" in schedules_page and "Вс выходной" in schedules_page
    assert timesheet_views.EMPLOYEES_ON.format(count=1) in schedules_page

    # Номер с отметками ждёт сопоставления; «Сопоставить» и «Не работник» убирают его.
    start = utc_now() - timedelta(hours=3)
    fake_time_clock.publish(
        portal_hotel.tenant_id,
        [
            ClockPunch(terminal_key="door", clock_user_id=number, punched_at=at, direction=d)
            for number, at, d in (
                ("17", start, ClockDirection.IN),
                ("17", start + timedelta(hours=2), ClockDirection.OUT),
                ("99", start, ClockDirection.IN),
            )
        ],
    )
    await timesheet_api.sync_punches()
    page = (await client.get(WORKERS)).text
    assert timesheet_views.unmapped_banner(2) in page
    assert "Номер 17 — 2 отметки с" in page and "Номер 99 — 1 отметка с" in page
    assert "Пятидневка" in page

    mapping = {"clock_user_id": "17", "employee_id": str(added.id)}
    assert (await _post(client, f"{API}/clock-ids", mapping))[0] == 200
    assert (await _post(client, f"{API}/clock-ids", {"clock_user_id": "99"}))[0] == 200
    taken = {"clock_user_id": "17", "employee_id": None}
    assert await _post(client, f"{API}/clock-ids", taken) == (409, "ERR-TIMESHEET-006")
    page = (await client.get(WORKERS)).text
    assert "Все номера с отметками сопоставлены" in page and 'data-unmap="17"' in page
    assert (await _post(client, f"{API}/clock-ids/unmap", {"clock_user_id": "17"}))[0] == 200
    assert "Номер 17 — 2 отметки с" in (await client.get(WORKERS)).text
    # «Не работник» по ошибке — номер виден с «Отвязать» и возвращается в ожидающие.
    assert 'data-unmap="99"' in page
    assert (await _post(client, f"{API}/clock-ids/unmap", {"clock_user_id": "99"}))[0] == 200
    page = (await client.get(WORKERS)).text
    assert "Номер 99 — 1 отметка с" in page and 'data-unmap="99"' not in page

    # «Изменить» не трогает дату увольнения, «Уволен с…» — карточку; увольнение до приёма — 422.
    edit = {"full_name": "Абаев Ерлан Серикович", "hired_on": "2026-01-10"}
    assert (await _post(client, f"{API}/employees/{added.id}", edit))[0] == 200
    dismissal = f"{API}/employees/{added.id}/dismissal"
    assert (await _post(client, dismissal, {"dismissed_on": "2026-12-01"}))[0] == 200
    assert await _post(client, dismissal, {"dismissed_on": "2025-12-01"}) == (
        422,
        "ERR-PLATFORM-002",
    )
    with tenant_context(portal_hotel.tenant_id):
        saved = await timesheet_api.get_employee(added.id)
    assert (saved.full_name, saved.position, str(saved.dismissed_on)) == (
        "Абаев Ерлан Серикович",
        None,
        "2026-12-01",
    )
    assert "Уволен с 01.12.2026" in (await client.get(WORKERS)).text
    # Уволенный до сегодняшнего дня больше не числится «по графику сейчас».
    assert timesheet_views.EMPLOYEES_ON.format(count=0) in (await client.get(SCHEDULES)).text
    missing = await _post(client, f"{API}/employees/{uuid.uuid4()}", edit)
    assert missing == (404, "ERR-TIMESHEET-001")


def test_unmapped_banner_agrees_with_the_number() -> None:
    assert timesheet_views.unmapped_banner(1) == "1 номер терминала не сопоставлен с работниками."
    assert timesheet_views.unmapped_banner(3) == "3 номера терминала не сопоставлены с работниками."
    assert (
        timesheet_views.unmapped_banner(11) == "11 номеров терминала не сопоставлены с работниками."
    )


async def test_viewer_downloads_month_file_and_others_do_not(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Бухгалтер")
    await _grant(portal_hotel.tenant_id, viewer_id, TimesheetAccess.VIEWER)
    with tenant_context(portal_hotel.tenant_id):
        await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(personnel_number="000017", full_name="Абаев Ерлан")
        )
    await submit_login(client, viewer_login)
    await submit_login(second_client, portal_hotel.login)  # менеджер без отметки

    page = (await client.get(f"{HOME}/timesheet")).text
    this_month = utc_now().astimezone(ZONE).strftime("%Y-%m")
    assert f'href="{EXPORT}?month={this_month}"' in page and "Скачать Excel" in page
    assert f'value="{this_month}"' in page

    response = await client.get(EXPORT, params={"month": "2026-11"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(XLSX)
    assert response.headers["cache-control"] == "no-store"
    assert "attachment" in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        workbook = archive.read("xl/workbook.xml").decode()
        shared = archive.read("xl/sharedStrings.xml").decode()
    assert all(f'name="{name}"' in workbook for name in ("Табель", "Для 1С", "Исправления"))
    assert "000017" in shared and "Абаев Ерлан" in shared
    assert (await client.get(EXPORT)).status_code == 200  # без месяца — текущий

    assert (await client.get(EXPORT, params={"month": "2026-13"})).status_code == 404
    assert (await second_client.get(EXPORT, params={"month": "2026-11"})).status_code == 404
