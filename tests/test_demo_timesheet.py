"""Табель демо-отеля на staging (#1477): выдуманные работники с графиком и номером терминала;
повторный сид ничего не меняет, заведённых руками работников не трогает."""

# ruff: noqa: F811

from __future__ import annotations

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.demo_timesheet import DEMO_EMPLOYEES, DEMO_SCHEDULES, seed_demo_timesheet
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    canonical_database,
    migrated_database_name,
)
from tests.test_showroom_tools import _configured_tenant


async def test_demo_timesheet_is_seeded_once(canonical_database: None) -> None:
    tenant_id = await _configured_tenant("timesheet-demo")
    await seed_demo_timesheet(tenant_id)
    await seed_demo_timesheet(tenant_id)
    with tenant_context(tenant_id):
        employees = await timesheet_api.list_employees()
        schedules = await timesheet_api.list_schedules()
        assignments = await timesheet_api.list_assignments()
    assert len(employees) == len(DEMO_EMPLOYEES)
    assert sorted(schedule.name for schedule in schedules) == sorted(
        schedule.name for schedule in DEMO_SCHEDULES
    )
    assert {assignment.employee_id for assignment in assignments} == {e.id for e in employees}
    assert all(len(employee.clock_user_ids) == 1 for employee in employees)
