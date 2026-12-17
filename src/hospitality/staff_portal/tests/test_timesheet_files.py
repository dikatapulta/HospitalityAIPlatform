"""Вкладка «Сверка» раздела «Табель» (spec 0096 §8; #1479): ведущий загружает файл и видит итог,
причина расхождения итогов сохраняется за месяц; смотрящему — без форм и 403; формы — по
источнику отметок отеля: файл — «Загрузить отметки», терминал — сверка с программой терминалов.

Файлы — CSV Fake-адаптера в порту (`tests/conftest.fake_time_clock`); время — от «сейчас»,
чтобы отметки не выходили из окна файла.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

import pytest
from httpx import AsyncClient

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.models import StaffRole
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.db import utc_now
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import timesheet_reconcile
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_timesheet_pages import (
    SAME_ORIGIN,
    ZONE,
    TerminalJournal,
    _grant,
    _hotel,
    _member,
    _post,
)
from tests.conftest import fake_time_clock  # noqa: F401  (фикстура для pytest)

HOME = f"/staff/{HOTEL_SLUG}"
RECONCILE = f"{HOME}/timesheet/reconcile"
API = f"{HOME}/api/timesheet"
WEEKDAYS = {"start": "00:00", "end": "23:59", "break_minutes": 0}


def _csv(*punches: tuple[str, datetime]) -> bytes:
    lines = ["terminal,clock_user_id,punched_at,direction"]
    lines += [f"door,{number},{moment.isoformat()},in" for number, moment in punches]
    return "\n".join(lines).encode()


async def _upload(client: AsyncClient, path: str, data: bytes, **fields: str) -> tuple[int, str]:
    response = await client.post(
        f"{API}{path}",
        files={"file": ("export.csv", data, "text/csv")},
        data=fields,
        headers=SAME_ORIGIN,
    )
    return response.status_code, response.text


async def _keeper(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    keeper_id, keeper_login = await _member(portal_hotel.tenant_id, StaffRole.STAFF, "Ведущая")
    await _grant(portal_hotel.tenant_id, keeper_id, TimesheetAccess.KEEPER)
    await submit_login(client, keeper_login)


async def test_keeper_reconciles_with_terminal_program_and_manual_totals(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_time_clock: TerminalJournal,
) -> None:
    await _keeper(client, portal_hotel)
    page = (await client.get(RECONCILE)).text
    assert "Загрузить выгрузку отметок" in page and "Загрузить итоги ручного табеля" in page
    assert 'data-path="/punch-file"' not in page
    start = utc_now() - timedelta(hours=3)
    month = start.astimezone(ZONE).strftime("%Y-%m")

    # Источник — терминал: загрузить отметки файлом нельзя, сверка ничего не пишет.
    assert (await _upload(client, "/punch-file", _csv(("17", start))))[0] == 404
    employee = {"personnel_number": "T17", "full_name": "Абаев Ерлан"}
    assert (await _post(client, f"{API}/employees", employee))[0] == 200
    with tenant_context(portal_hotel.tenant_id):
        [added] = await timesheet_api.list_employees()
    mapping = {"clock_user_id": "17", "employee_id": str(added.id)}
    fake_time_clock.publish(
        portal_hotel.tenant_id, [ClockPunch("door", "17", start, ClockDirection.IN)]
    )
    await timesheet_api.sync_punches()
    assert (await _post(client, f"{API}/clock-ids", mapping))[0] == 200
    later = start + timedelta(hours=1)
    status, html = await _upload(client, "/reconcile/clock", _csv(("17", start), ("17", later)))
    assert status == 200
    assert timesheet_reconcile.CLOCK_SUMMARY.format(matched=1, program=1, ours=0) in html
    assert (
        "Абаев Ерлан" in html
        and timesheet_reconcile.SIDE_LABELS[timesheet_api.ClockSide.PROGRAM_ONLY] in html
    )

    # Файл не разобран — код и строка, без содержимого.
    broken = await client.post(
        f"{API}/reconcile/clock",
        files={"file": ("x.csv", _csv(("17", start)) + b"\ndoor,999999,yesterday,in", "text/csv")},
        headers=SAME_ORIGIN,
    )
    assert broken.status_code == 422
    assert broken.json()["error"]["details"] == [{"problem": "time", "line": 3}]

    # Форма отеля по ФИО: ненайденному — подсказка и без выбора причины.
    form = "№;ФИО;Итого отработано за месяц\n1;Ким Виктор;8\n".encode()
    status, html = await _upload(client, "/reconcile/manual", form, month=month)
    assert status == 200
    assert "Ким Виктор — по ФИО не нашли работника табеля" in html
    assert timesheet_reconcile.NOT_FOUND_HINT in html and "<select data-reason" not in html

    # Ручной табель: расхождения с выбором причины; причина держится за месяц.
    totals = "Таб. №;Дней;Часов\nT17;1;0\nT99;1;8\n".encode()
    status, html = await _upload(client, "/reconcile/manual", totals, month=month)
    assert status == 200
    assert "T99 — нет среди работников табеля" in html and f'data-month="{month}"' in html
    reason = {"month": month, "personnel_number": "T99", "reason": "manual_error"}
    assert (await _post(client, f"{API}/reconcile/reasons", reason))[0] == 200
    _, html = await _upload(client, "/reconcile/manual", totals, month=month)
    assert '<option value="manual_error" selected>Ошибка ручного табеля</option>' in html
    assert (await _upload(client, "/reconcile/manual", totals, month="2026-13"))[0] == 422
    bad = {**reason, "personnel_number": " T99"}
    assert await _post(client, f"{API}/reconcile/reasons", bad) == (422, "ERR-PLATFORM-002")

    # Без Origin загрузка — отказ CSRF-щита; смотрящему — страница без форм и 403.
    no_origin = await client.post(
        f"{API}/reconcile/manual", files={"file": ("x.csv", totals, "text/csv")}
    )
    assert no_origin.status_code == 403
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, StaffRole.SENIOR, "Смотрит")
    await _grant(portal_hotel.tenant_id, viewer_id, TimesheetAccess.VIEWER)
    await submit_login(second_client, viewer_login)
    page = (await second_client.get(RECONCILE)).text
    assert "может только ведущий табель" in page and "data-upload-form" not in page
    status, html = await _upload(second_client, "/reconcile/manual", totals, month=month)
    assert status == 403 and "ERR-AUTH-003" in html


async def test_file_source_loads_punches_from_the_cabinet(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_time_clock: TerminalJournal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timesheet_api, "file_is_source", lambda: True)
    await _keeper(client, portal_hotel)
    page = (await client.get(RECONCILE)).text
    assert "Загрузить отметки" in page and 'data-path="/reconcile/clock"' not in page
    start = utc_now() - timedelta(hours=3)

    data = _csv(("17", start), ("17", start + timedelta(hours=2)))
    status, html = await _upload(client, "/punch-file", data)
    assert status == 200 and "В файле 2 отметки, новых — 2." in html
    _, html = await _upload(client, "/punch-file", data)
    assert "новых — 0" in html
    assert (await _upload(client, "/reconcile/clock", data))[0] == 404
    years_off = _csv(("17", start), ("17", start - timedelta(days=20 * 365)))
    refused = await client.post(
        f"{API}/punch-file", files={"file": ("x.csv", years_off, "text/csv")}, headers=SAME_ORIGIN
    )
    assert refused.json()["error"]["details"] == [{"problem": "time", "line": 3}]


def test_month_period_and_difference_texts() -> None:
    period = timesheet_reconcile.month_period
    assert period("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))
    assert period("2026-12") == (date(2026, 12, 1), date(2026, 12, 31))
    assert period("2026-13") is None and period("1999-01") is None and period("2026-1") is None

    known = uuid.uuid4()
    rows = (
        timesheet_api.ManualTotalsRow(
            personnel_number="T1",
            employee_id=known,
            manual_days=21,
            manual_minutes=10_050,
            days=20,
            minutes=10_140,
        ),
        timesheet_api.ManualTotalsRow(
            personnel_number="T2",
            employee_id=None,
            manual_days=None,
            manual_minutes=None,
            days=3,
            minutes=1_440,
        ),
        timesheet_api.ManualTotalsRow(
            personnel_number="T3",
            employee_id=None,
            manual_days=1,
            manual_minutes=60,
            days=1,
            minutes=60,
        ),
    )
    result = timesheet_reconcile.manual_result(rows, {known: "Абаев Ерлан"}, "2026-12")
    assert result["summary"] == "Работников в сверке: 3 · совпало 1 · расходится 2"
    first, second = result["rows"]
    assert (first["employee"], first["days"], first["hours"], first["difference"]) == (
        "Абаев Ерлан · T1",
        "21 / 20",
        "167:30 / 169:00",
        "дней +1 · часов −1:30",
    )
    assert (second["days"], second["difference"]) == ("— / 3", "нет в файле")
    assert result["not_found"] is None

    # Форма без колонки дней: дни не сравниваются; строка по ФИО без работника — без номера.
    by_name = (
        rows[0].model_copy(update={"manual_days": None, "manual_minutes": 10_140}),
        timesheet_api.ManualTotalsRow(
            personnel_number=None,
            full_name="Ким Виктор",
            employee_id=None,
            manual_days=None,
            manual_minutes=480,
            days=0,
            minutes=0,
        ),
    )
    result = timesheet_reconcile.manual_result(by_name, {known: "Абаев Ерлан"}, "2026-12")
    assert result["summary"] == "Работников в сверке: 2 · совпало 1 · расходится 1"
    (only,) = result["rows"]
    assert (only["number"], only["employee"], only["hours"], only["difference"]) == (
        "",
        "Ким Виктор — по ФИО не нашли работника табеля",
        "8:00 / 0:00",
        "часов +8:00",
    )
    assert result["not_found"] == timesheet_reconcile.NOT_FOUND_HINT
