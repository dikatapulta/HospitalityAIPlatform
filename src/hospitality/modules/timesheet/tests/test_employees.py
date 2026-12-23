"""Работники табеля и номера в терминале (spec 0096 §4, §6, §10)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet.models import TimesheetEmployee, TimesheetPunch
from hospitality.modules.timesheet.tests.conftest import Hotel
from hospitality.platform.models import User
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

_START = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


def _employee(
    number: str = "000123", name: str = "Ахметова Дана Сериковна", **fields: object
) -> timesheet_api.EmployeeCreate:
    return timesheet_api.EmployeeCreate(
        personnel_number=number,
        full_name=name,
        position="Горничная",
        department="Служба номерного фонда",
        **fields,  # type: ignore[arg-type]
    )


async def _punch(clock_user_id: str, minutes: int) -> None:
    async with session_scope() as session:
        session.add(
            TimesheetPunch(
                terminal_key="entrance",
                clock_user_id=clock_user_id,
                punched_at=_START + timedelta(minutes=minutes),
                direction="in",
                source=timesheet_api.PunchSource.SYNC,
            )
        )


async def test_add_and_list_employees(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        added = await timesheet_api.add_employee(
            _employee(hired_on=date(2025, 3, 1), user_id=hotel.member_id)
        )
        await timesheet_api.add_employee(_employee("000007", "Бекова Айгерим"))
        listed = await timesheet_api.list_employees()

    assert [employee.full_name for employee in listed] == [
        "Ахметова Дана Сериковна",
        "Бекова Айгерим",
    ]
    assert listed[0] == added
    assert (added.hired_on, added.user_id, added.clock_user_ids) == (
        date(2025, 3, 1),
        hotel.member_id,
        (),
    )


async def test_personnel_number_is_unique_in_hotel(hotel: Hotel, other_hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await timesheet_api.add_employee(_employee())
        with pytest.raises(AppError) as error:
            await timesheet_api.add_employee(_employee(name="Другой человек"))
    assert error.value.code == timesheet_api.ERR_TIMESHEET_NUMBER_TAKEN
    # Тот же табельный номер в другом отеле — другой человек.
    with tenant_context(other_hotel.tenant_id):
        await timesheet_api.add_employee(_employee())


async def test_update_keeps_personnel_number(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        added = await timesheet_api.add_employee(_employee())
        updated = await timesheet_api.update_employee(
            added.id,
            timesheet_api.EmployeeFields(
                full_name="Ахметова Дана", dismissed_on=date(2026, 12, 31)
            ),
        )
    assert (updated.personnel_number, updated.full_name, updated.position) == (
        "000123",
        "Ахметова Дана",
        None,
    )
    assert updated.dismissed_on == date(2026, 12, 31)


async def test_foreign_or_missing_employee_is_not_found(hotel: Hotel, other_hotel: Hotel) -> None:
    with tenant_context(other_hotel.tenant_id):
        foreign = await timesheet_api.add_employee(_employee())
    with tenant_context(hotel.tenant_id):
        for employee_id in (foreign.id, uuid.uuid4()):
            with pytest.raises(AppError) as error:
                await timesheet_api.get_employee(employee_id)
            assert error.value.code == timesheet_api.ERR_TIMESHEET_NOT_FOUND
        with pytest.raises(AppError) as mapping:
            await timesheet_api.map_clock_id("17", foreign.id, actor_user_id=None)
    assert mapping.value.code == timesheet_api.ERR_TIMESHEET_NOT_FOUND


async def test_user_of_another_hotel_cannot_be_linked(hotel: Hotel, other_hotel: Hotel) -> None:
    async with platform_session_scope() as session:
        stranger = User(display_name="Без членства")
        session.add(stranger)
        await session.flush()
        stranger_id = stranger.id
    with tenant_context(hotel.tenant_id):
        for user_id in (other_hotel.member_id, stranger_id):
            with pytest.raises(AppError) as error:
                await timesheet_api.add_employee(_employee(user_id=user_id))
            assert error.value.code == timesheet_api.ERR_TIMESHEET_NOT_FOUND
        async with session_scope() as session:
            assert await session.scalar(select(TimesheetEmployee.id)) is None


def test_dismissal_before_hire_is_rejected() -> None:
    with pytest.raises(ValueError):
        _employee(hired_on=date(2026, 5, 1), dismissed_on=date(2026, 4, 30))


def test_year_typo_in_dates_is_rejected() -> None:
    # «26» вместо «2026» в поле даты: график с 0026 года пересчитал бы века дней работника.
    with pytest.raises(ValueError):
        _employee(hired_on=date(26, 5, 1))
    with pytest.raises(ValueError):
        timesheet_api.AssignmentCreate(
            employee_id=uuid.uuid4(), schedule_id=uuid.uuid4(), valid_from=date(26, 5, 1)
        )
    timesheet_api.AssignmentCreate(
        employee_id=uuid.uuid4(), schedule_id=uuid.uuid4(), valid_from=date(2026, 5, 1)
    )


async def test_unmapped_numbers_wait_and_mapping_hides_them(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await _punch("17", 60)
        await _punch("17", 0)
        await _punch("0042", 30)
        employee = await timesheet_api.add_employee(_employee())

        waiting = await timesheet_api.list_unmapped_clock_ids()
        assert [(row.clock_user_id, row.punches, row.first_punched_at) for row in waiting] == [
            ("17", 2, _START),
            ("0042", 1, _START + timedelta(minutes=30)),
        ]

        mapped = await timesheet_api.map_clock_id("17", employee.id, actor_user_id=hotel.member_id)
        not_employee = await timesheet_api.map_clock_id("0042", None, actor_user_id=None)
        assert (mapped.employee_id, mapped.mapped_by_id) == (employee.id, hotel.member_id)
        assert not_employee.employee_id is None
        assert await timesheet_api.list_unmapped_clock_ids() == []
        assert (await timesheet_api.get_employee(employee.id)).clock_user_ids == ("17",)

        # Снятое сопоставление возвращает номер в ожидание; отметки на месте.
        assert await timesheet_api.unmap_clock_id("17") is True
        assert await timesheet_api.unmap_clock_id("17") is False
        assert [row.clock_user_id for row in await timesheet_api.list_unmapped_clock_ids()] == [
            "17"
        ]


async def test_taken_number_is_not_remapped_silently(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        first = await timesheet_api.add_employee(_employee())
        second = await timesheet_api.add_employee(_employee("000007", "Бекова Айгерим"))
        mapped = await timesheet_api.map_clock_id("17", first.id, actor_user_id=None)
        # Повтор того же — прежняя строка (P-8).
        assert await timesheet_api.map_clock_id("17", first.id, actor_user_id=None) == mapped
        for target in (second.id, None):
            with pytest.raises(AppError) as error:
                await timesheet_api.map_clock_id("17", target, actor_user_id=None)
            assert error.value.code == timesheet_api.ERR_TIMESHEET_NUMBER_TAKEN
        assert (await timesheet_api.get_employee(first.id)).clock_user_ids == ("17",)


@pytest.mark.parametrize("number", ["", " 17", "1" * 25])
async def test_malformed_terminal_number_is_rejected(hotel: Hotel, number: str) -> None:
    with tenant_context(hotel.tenant_id), pytest.raises(ValueError):
        await timesheet_api.map_clock_id(number, None, actor_user_id=None)
