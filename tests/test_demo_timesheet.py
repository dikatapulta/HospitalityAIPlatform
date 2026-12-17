"""Табель демо-отеля на staging (#1477): выдуманные работники с графиком и номером терминала
и отметки за последний месяц; повторный сид ничего не меняет, заведённых руками работников
не трогает."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import timedelta

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.demo_timesheet import (
    DEMO_EMPLOYEES,
    DEMO_SCHEDULES,
    seed_demo_timesheet,
)
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    canonical_database,
    fake_time_clock,
    migrated_database_name,
)
from tests.test_showroom_tools import _configured_tenant


async def test_demo_timesheet_is_seeded_once(
    canonical_database: None, fake_time_clock: object
) -> None:
    tenant_id = await _configured_tenant("timesheet-demo")
    await seed_demo_timesheet(tenant_id)
    with tenant_context(tenant_id):
        days_before = await timesheet_api.list_days(
            utc_now().date() - timedelta(days=40), utc_now().date() - timedelta(days=1)
        )
    await seed_demo_timesheet(tenant_id)
    with tenant_context(tenant_id):
        employees = await timesheet_api.list_employees()
        schedules = await timesheet_api.list_schedules()
        assignments = await timesheet_api.list_assignments()
        days = await timesheet_api.list_days(
            utc_now().date() - timedelta(days=40), utc_now().date() - timedelta(days=1)
        )
    assert len(employees) == len(DEMO_EMPLOYEES)
    assert sorted(schedule.name for schedule in schedules) == sorted(
        schedule.name for schedule in DEMO_SCHEDULES
    )
    assert {assignment.employee_id for assignment in assignments} == {e.id for e in employees}
    assert all(len(employee.clock_user_ids) == 1 for employee in employees)
    # Отметки легли в дни и не удвоились повтором сида.
    assert days == days_before
    if utc_now().day > 1:  # первого числа график только начался — дней до вчера нет
        assert any(day.worked_minutes for day in days)
