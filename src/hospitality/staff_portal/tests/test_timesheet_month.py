"""Вкладки месяца «Табеля» в кабинете (spec 0096 §6, §10; #1477): сетка «работник × дни»,
«Требует внимания», карточка дня, «Исправить день», закрытие месяца паролем и повторное
открытие с причиной. Смотрящий видит без кнопок и получает 403, менеджер без отметки — 404."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from typing import Protocol
from zoneinfo import ZoneInfo

from httpx import AsyncClient

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import HotelProfile, TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import timesheet_month
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from hospitality.staff_portal.tests.test_timesheet_pages import (
    TerminalJournal,
    _grant,
    _hotel,
    _member,
    _post,
)
from tests.conftest import fake_time_clock  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD

HOME = f"/staff/{HOTEL_SLUG}"
API = f"{HOME}/api/timesheet"
ZONE = ZoneInfo("Asia/Almaty")
MONDAY = date(2026, 11, 2)
NOVEMBER = "2026-11"
FIVE_DAYS = timesheet_api.ScheduleFields(
    name="Пятидневка",
    kind=timesheet_api.ScheduleKind.WEEKLY,
    days=(timesheet_api.ShiftSpec(start=time(9), end=time(18)),) * 5 + (None, None),
)


async def _worker(tenant_id: uuid.UUID, actor: uuid.UUID) -> uuid.UUID:
    with tenant_context(tenant_id):
        employee = await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number="000017", full_name="Абаев Ерлан", department="Ресепшен"
            )
        )
        schedule = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=actor)
        await timesheet_api.assign_schedule(
            timesheet_api.AssignmentCreate(
                employee_id=employee.id, schedule_id=schedule.id, valid_from=date(2026, 11, 1)
            ),
            actor_user_id=actor,
        )
        await timesheet_api.map_clock_id("17", employee.id, actor_user_id=actor)
    return employee.id


async def test_keeper_corrects_days_closes_and_reopens_the_month(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_time_clock: TerminalJournal,
    shared_redis: object,
) -> None:
    """`shared_redis` — вызов подтверждения живёт между запросами, и ключ шифрования."""
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая")
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Бухгалтер")
    await _grant(portal_hotel.tenant_id, keeper_id, TimesheetAccess.KEEPER)
    await _grant(portal_hotel.tenant_id, viewer_id, TimesheetAccess.VIEWER)
    employee_id = await _worker(portal_hotel.tenant_id, keeper_id)
    moment = datetime.combine(MONDAY, time(9), tzinfo=ZONE).astimezone(UTC)
    fake_time_clock.publish(
        portal_hotel.tenant_id,
        [ClockPunch("entrance", "17", moment, ClockDirection.UNKNOWN)],
    )
    await timesheet_api.sync_punches()
    await submit_login(client, keeper_login)

    page = (await client.get(f"{HOME}/timesheet", params={"month": NOVEMBER})).text
    assert "Абаев Ерлан" in page and 'class="ts-dot"' in page
    assert "21 день ждёт решения — без них месяц не закрыть." in page  # будни ноября
    assert "Закрыть месяц" in page and "Сначала разберите" in page
    attention = (await client.get(f"{HOME}/timesheet/attention", params={"month": NOVEMBER})).text
    assert "Нет отметки ухода" in attention and "Смена по графику, отметок нет" in attention
    card = (await client.get(f"{HOME}/timesheet/days/{employee_id}/{MONDAY}")).text
    assert "09:00 · entrance" in card and "Исправить день" in card
    assert "График: Пятидневка, 09:00–18:00, перерыв 60 мин" in card

    fix = {
        "employee_id": str(employee_id),
        "kind": "time",
        "work_date": str(MONDAY),
        "came": "09:00",
        "left": "18:00",
        "reason": "Забыл(а) отметиться",
    }
    assert (await _post(client, f"{API}/corrections", fix))[0] == 200
    absence = {
        "employee_id": str(employee_id),
        "kind": "absence",
        "work_date": "2026-11-03",
        "date_to": "2026-11-30",
        "code": "ОТ",
        "reason": "Другое",
    }
    assert await _post(client, f"{API}/corrections", absence) == (422, "ERR-TIMESHEET-003")
    absence["comment"] = "Отпуск по приказу"
    assert (await _post(client, f"{API}/corrections", absence))[0] == 200
    page = (await client.get(f"{HOME}/timesheet", params={"month": NOVEMBER})).text
    assert 'class="ts-pencil"' in page and "Сначала разберите" not in page
    card = (await client.get(f"{HOME}/timesheet/days/{employee_id}/{MONDAY}")).text
    assert "Приход и уход: 09:00–18:00 · Забыл(а) отметиться" in card

    # Смотрящий: тот же месяц без кнопок, действие — 403.
    await submit_login(second_client, viewer_login)
    seen = (await second_client.get(f"{HOME}/timesheet/days/{employee_id}/{MONDAY}")).text
    assert "Журнал дня" in seen and "Исправить день" not in seen
    assert "Закрыть месяц" not in (await second_client.get(f"{HOME}/timesheet")).text
    assert await _post(second_client, f"{API}/corrections", fix) == (403, "ERR-AUTH-003")

    intent = {"intent": {"kind": "close"}}
    begun = await client.post(f"{API}/months/{NOVEMBER}/begin", json=intent, headers=_ORIGIN)
    assert begun.status_code == 200
    done = await client.post(
        f"{API}/months/{NOVEMBER}/complete",
        json={**intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=_ORIGIN,
    )
    assert done.json() == {"status": "closed"}
    page = (await client.get(f"{HOME}/timesheet", params={"month": NOVEMBER})).text
    assert "Месяц закрыт" in page and "Открыть месяц заново" in page
    card = (await client.get(f"{HOME}/timesheet/days/{employee_id}/{MONDAY}")).text
    assert "Месяц закрыт — день не исправляется." in card and "Исправить день" not in card
    assert await _post(client, f"{API}/corrections", fix) == (409, "ERR-TIMESHEET-002")

    reopen = {"reason": "Отпуск перенесли"}
    assert (await _post(client, f"{API}/months/{NOVEMBER}/reopen", reopen))[0] == 200
    page = (await client.get(f"{HOME}/timesheet", params={"month": NOVEMBER})).text
    assert "Месяц открыт" in page and "Открыт заново" in page and "Отпуск перенесли" in page


async def test_month_tabs_need_the_mark(
    client: AsyncClient, portal_hotel: PortalHotel, fake_time_clock: TerminalJournal
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)  # менеджер без отметки
    for path in ("timesheet", "timesheet/attention", f"timesheet/days/{uuid.uuid4()}/{MONDAY}"):
        assert (await client.get(f"{HOME}/{path}")).status_code == 404
    assert (await _post(client, f"{API}/months/{NOVEMBER}/reopen", {"reason": "x"}))[0] == 404


class TerminalStates(TerminalJournal, Protocol):
    """Тот же Fake-источник — ещё и с терминалами (#1481)."""

    def add_terminal(self, tenant_id: uuid.UUID, key: str, name: str) -> object: ...

    def set_clock_drift(self, tenant_id: uuid.UUID, key: str, seconds: int | None) -> object: ...


async def test_terminal_banner_on_month_tabs(
    client: AsyncClient, portal_hotel: PortalHotel, fake_time_clock: TerminalStates
) -> None:
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая")
    await _grant(portal_hotel.tenant_id, keeper_id, TimesheetAccess.KEEPER)
    fake_time_clock.add_terminal(portal_hotel.tenant_id, "entrance", "Служебный вход")
    fake_time_clock.set_clock_drift(portal_hotel.tenant_id, "entrance", 300)
    await timesheet_api.sync_punches()
    await submit_login(client, keeper_login)

    for path in ("timesheet", "timesheet/attention"):
        page = (await client.get(f"{HOME}/{path}", params={"month": NOVEMBER})).text
        assert "Часы терминала «Служебный вход» расходятся с сервером на 5 мин." in page


def test_terminal_banner_wording() -> None:
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
    )
    since = datetime(2026, 12, 17, 3, 5, tzinfo=UTC)
    kind = timesheet_api.NoticeKind
    banner = timesheet_month.terminal_banner
    assert banner(timesheet_api.TerminalNotice(kind.SILENT, "Вход", since), config) == (
        "Терминал «Вход» не отвечает с 17.12.2026 08:05. Отметки, сделанные на нём, придут, "
        "когда связь вернётся. Если терминал выключен, отметиться на нём нельзя — сообщите IT "
        "отеля."
    )
    assert banner(timesheet_api.TerminalNotice(kind.LOG_CLEARED, None, since), config) == (
        "Журнал терминалов очищен 17.12.2026 08:05. Отметки, которые не успели прийти, могли "
        "пропасть — сверьте эти дни с программой терминалов на вкладке «Сверка»."
    )
    assert banner(timesheet_api.TerminalNotice(kind.LOG_CLEARED, "Вход", since), config).startswith(
        "Журнал терминала «Вход» очищен 17.12.2026 08:05."
    )
    assert banner(timesheet_api.TerminalNotice(kind.CLOCK_DRIFT, "Вход", since, -150), config) == (
        "Часы терминала «Вход» расходятся с сервером на 2 мин. Время отметок с него сдвинуто "
        "на столько же — попросите IT отеля выставить время на терминале."
    )


def test_hours_and_banner_wording() -> None:
    assert [timesheet_month.hours_text(m) for m in (480, 450, 675, 0)] == ["8", "7,5", "11,25", "0"]
    assert timesheet_month.pending_banner(1) == "1 день ждёт решения — без них месяц не закрыть."
    assert timesheet_month.pending_banner(3) == "3 дня ждут решения — без них месяц не закрыть."


_ORIGIN = {"origin": "https://test"}
