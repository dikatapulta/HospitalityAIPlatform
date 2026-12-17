"""Исправления дня (spec 0096 §6, §10; #1477): строка журнала на каждое исправление, расчёт
поверх отметок, «Вернуть расчёт по отметкам», проверки по настройке отеля, изоляция отелей."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet.models import TimesheetPunch
from hospitality.modules.timesheet.month_models import TimesheetCorrection
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal
from hospitality.modules.timesheet.tests.test_days import MONDAY, ZONE, at, punch, week, worker
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_file_storage  # noqa: F401  (ключ шифрования комментария)

Kind = timesheet_api.DeviationKind
FIX = timesheet_api.CorrectionKind
FORGOT = "Забыл(а) отметиться"
TUESDAY = MONDAY + timedelta(days=1)
SATURDAY = MONDAY + timedelta(days=5)


async def correct(hotel: Hotel, employee_id: uuid.UUID, **fields: Any) -> None:
    fields.setdefault("work_date", MONDAY)
    fields.setdefault("reason", FORGOT)
    with tenant_context(hotel.tenant_id):
        await timesheet_api.correct_day(
            timesheet_api.CorrectionCreate(employee_id=employee_id, **fields),
            actor_user_id=hotel.member_id,
        )


async def rejected(hotel: Hotel, employee_id: uuid.UUID, **fields: Any) -> tuple[str, Any]:
    with pytest.raises(AppError) as caught:
        await correct(hotel, employee_id, **fields)
    details = caught.value.details or [{}]
    return caught.value.code, details[0].get("problem")


async def test_time_correction_replaces_session_and_reset_returns_punches(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    employee_id = await worker(hotel)
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 9))])
    await timesheet_api.sync_punches()
    monday = (await week(hotel))[MONDAY]
    assert [item.kind for item in monday.deviations] == [Kind.MISSING_OUT]
    assert monday.needs_decision and not monday.corrected

    await correct(hotel, employee_id, kind=FIX.TIME, came=time(9), left=time(18))
    monday = (await week(hotel))[MONDAY]
    assert (monday.worked_minutes, monday.deviations, monday.needs_decision) == (480, (), False)
    assert monday.corrected and monday.last_out == at(MONDAY, 18)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(TimesheetPunch)) == 1

    # Новая пачка отметок не стирает исправление: оно входит в каждый пересчёт.
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 12))])
    await timesheet_api.sync_punches()
    assert (await week(hotel))[MONDAY].worked_minutes == 480

    await correct(hotel, employee_id, kind=FIX.RESET)
    monday = (await week(hotel))[MONDAY]
    # Снова по отметкам: 9:00 и 12:00 — три часа и ранний уход.
    assert (monday.worked_minutes, monday.corrected) == (180, False)
    assert [item.kind for item in monday.deviations] == [Kind.EARLY_LEAVE]
    with tenant_context(hotel.tenant_id):
        journal = await timesheet_api.list_corrections(employee_id, MONDAY)
    assert [row.kind for row in journal] == [FIX.TIME, FIX.RESET]
    assert journal[0].change == "Приход и уход: 09:00–18:00"
    assert journal[1].change == "Возвращён расчёт по отметкам"


async def test_absence_over_several_days_settles_shifts_without_punches(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    employee_id = await worker(hotel)
    await timesheet_api.sync_punches()
    assert (await week(hotel))[TUESDAY].needs_decision

    await correct(
        hotel,
        employee_id,
        kind=FIX.ABSENCE,
        work_date=TUESDAY,
        date_to=TUESDAY + timedelta(days=1),
        code="Б",
        reason="Документ об отсутствии: отпуск, больничный, командировка",
    )
    days = await week(hotel)
    for day in (TUESDAY, TUESDAY + timedelta(days=1)):
        assert (days[day].absence_code, days[day].needs_decision, days[day].deviations) == (
            "Б",
            False,
            (),
        )
    assert days[MONDAY].needs_decision and days[MONDAY].absence_code is None
    with tenant_context(hotel.tenant_id):
        journal = await timesheet_api.list_corrections(employee_id, TUESDAY + timedelta(days=1))
    assert journal[0].change == "Причина отсутствия: Б, 03.11–04.11"


async def test_overtime_shift_and_as_scheduled(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    employee_id = await worker(hotel)
    fake_time_clock.publish(
        hotel.tenant_id,
        [
            punch(at(MONDAY, 8)),
            punch(at(MONDAY, 19)),
            punch(at(TUESDAY, 20)),
            punch(at(TUESDAY + timedelta(days=1), 8)),
        ],
    )
    await timesheet_api.sync_punches()
    monday = (await week(hotel))[MONDAY]
    assert monday.over_schedule_minutes == 120
    assert Kind.OVER_SCHEDULE in [item.kind for item in monday.deviations]

    await correct(
        hotel,
        employee_id,
        kind=FIX.OVERTIME,
        minutes=60,
        reason="Сверхурочная работа по распоряжению",
    )
    monday = (await week(hotel))[MONDAY]
    assert monday.overtime_minutes == 60 and monday.deviations == ()

    # Подменился на ночь: другая смена в этот день — отметки ложатся на неё.
    await correct(
        hotel,
        employee_id,
        kind=FIX.SHIFT,
        work_date=TUESDAY,
        shift=timesheet_api.ShiftSpec(start=time(20), end=time(8), break_minutes=60),
        reason="Подмена или изменение графика",
    )
    tuesday = (await week(hotel))[TUESDAY]
    assert tuesday.corrected and tuesday.scheduled_minutes == 660
    assert tuesday.shift_start == at(TUESDAY, 20) and not tuesday.needs_decision

    wednesday = TUESDAY + timedelta(days=1)
    await correct(hotel, employee_id, kind=FIX.AS_SCHEDULED, work_date=wednesday + timedelta(1))
    thursday = (await week(hotel))[wednesday + timedelta(days=1)]
    assert (thursday.worked_minutes, thursday.needs_decision) == (480, False)

    assert await rejected(hotel, employee_id, kind=FIX.AS_SCHEDULED, work_date=SATURDAY) == (
        "ERR-TIMESHEET-003",
        "no_shift",
    )


async def test_hotel_rules_and_ownership_are_checked(
    hotel: Hotel, other_hotel: Hotel, fake_time_clock: TerminalJournal, fake_file_storage: object
) -> None:
    employee_id = await worker(hotel)
    other_id = await worker(other_hotel)
    as_scheduled: dict[str, Any] = {"kind": FIX.AS_SCHEDULED}

    assert await rejected(hotel, employee_id, **as_scheduled, reason="Просто так") == (
        "ERR-TIMESHEET-003",
        "reason",
    )
    assert await rejected(hotel, employee_id, **as_scheduled, reason="Другое") == (
        "ERR-TIMESHEET-003",
        "comment",
    )
    assert await rejected(hotel, employee_id, kind=FIX.ABSENCE, code="Я") == (
        "ERR-TIMESHEET-003",
        "code",
    )
    future = datetime.now(ZONE).date() + timedelta(days=3)
    assert await rejected(hotel, employee_id, **as_scheduled, work_date=future) == (
        "ERR-TIMESHEET-003",
        "future",
    )
    # Работник другого отеля под этим отелем не виден (RLS) — как несуществующий.
    assert await rejected(hotel, other_id, **as_scheduled) == ("ERR-TIMESHEET-001", None)

    await correct(
        hotel, employee_id, **as_scheduled, reason="Другое", comment="Был на выезде с гостем"
    )
    with tenant_context(hotel.tenant_id):
        journal = await timesheet_api.list_corrections(employee_id, MONDAY)
        async with session_scope() as session:
            stored = await session.scalar(select(TimesheetCorrection))
    assert journal[0].comment == "Был на выезде с гостем"
    assert stored is not None and stored.comment_ciphertext is not None
    assert "выезде".encode() not in stored.comment_ciphertext
    with tenant_context(other_hotel.tenant_id):
        assert await timesheet_api.list_corrections(employee_id, MONDAY) == []
