"""Графики и назначения графика работнику с даты (spec 0096 §4).

График не правится: другой режим — новый график и назначение с даты. Так прошлые дни табеля
остаются посчитанными тем графиком, что действовал, а правка задним числом не переписывает
месяц, который уже сверили. Назначение на ту же дату заменяет прежнее (P-8) и пересчитывает
дни работника с этой даты по сегодня — той же транзакцией.

Права (`timesheet_access`) проверяет вызывающий — кабинет (#1477). В логах — только id.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.timesheet.days import recalculate_in_session, today_local
from hospitality.modules.timesheet.errors import ERR_TIMESHEET_NOT_FOUND
from hospitality.modules.timesheet.models import (
    ScheduleKind,
    TimesheetEmployee,
    TimesheetSchedule,
    TimesheetScheduleAssignment,
)
from hospitality.modules.timesheet.schemas import (
    AssignmentCreate,
    AssignmentRead,
    ScheduleFields,
    ScheduleRead,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)


async def create_schedule(data: ScheduleFields, *, actor_user_id: uuid.UUID | None) -> ScheduleRead:
    async with session_scope() as session:
        schedule = TimesheetSchedule(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            name=data.name,
            kind=data.kind,
            accounting=data.accounting,
            period_months=data.period_months,
            days=[day.model_dump(mode="json") if day else None for day in data.days],
            holidays_off=data.holidays_off,
            created_by_id=actor_user_id,
            created_at=utc_now(),
        )
        session.add(schedule)
        await session.flush()
        read = ScheduleRead.model_validate(schedule)
    logger.info("timesheet.schedule_created", schedule_id=str(read.id))
    return read


async def get_schedule(schedule_id: uuid.UUID) -> ScheduleRead:
    async with session_scope() as session:
        schedule = await session.get(TimesheetSchedule, schedule_id)
        if schedule is None:
            raise _not_found(f"Schedule {schedule_id} not found")
        return ScheduleRead.model_validate(schedule)


async def list_schedules() -> list[ScheduleRead]:
    async with session_scope() as session:
        schedules = await session.scalars(
            select(TimesheetSchedule).order_by(TimesheetSchedule.name, TimesheetSchedule.id)
        )
        return [ScheduleRead.model_validate(item) for item in schedules]


async def assign_schedule(
    data: AssignmentCreate, *, actor_user_id: uuid.UUID | None
) -> AssignmentRead:
    """Назначить график с даты; дни работника с этой даты по сегодня пересчитываются."""
    async with session_scope() as session:
        if await session.get(TimesheetEmployee, data.employee_id) is None:
            raise _not_found(f"Employee {data.employee_id} not found")
        schedule = await session.get(TimesheetSchedule, data.schedule_id)
        if schedule is None:
            raise _not_found(f"Schedule {data.schedule_id} not found")
        cycle_start = (
            (data.cycle_start or data.valid_from) if schedule.kind is ScheduleKind.CYCLE else None
        )
        values = {
            "schedule_id": data.schedule_id,
            "cycle_start": cycle_start,
            "assigned_by_id": actor_user_id,
            "assigned_at": utc_now(),
        }
        assignment_id = await session.scalar(
            insert(TimesheetScheduleAssignment)
            .values(
                id=uuid.uuid4(),
                tenant_id=current_tenant_id(),
                employee_id=data.employee_id,
                valid_from=data.valid_from,
                **values,
            )
            .on_conflict_do_update(
                index_elements=["tenant_id", "employee_id", "valid_from"], set_=values
            )
            .returning(TimesheetScheduleAssignment.id)
        )
        assignment = (
            await session.scalars(
                select(TimesheetScheduleAssignment).where(
                    TimesheetScheduleAssignment.id == assignment_id
                )
            )
        ).one()
        read = AssignmentRead.model_validate(assignment)
        today = await today_local()
        if data.valid_from <= today:
            await recalculate_in_session(session, [data.employee_id], data.valid_from, today)
    logger.info(
        "timesheet.schedule_assigned",
        employee_id=str(data.employee_id),
        schedule_id=str(data.schedule_id),
    )
    return read


async def list_assignments(employee_id: uuid.UUID | None = None) -> list[AssignmentRead]:
    """Назначения работника (None — всех работников отеля) по дате «с»: действует последнее
    не позже дня. Колонке «График» кабинета нужны все сразу — одним запросом."""
    query = select(TimesheetScheduleAssignment).order_by(
        TimesheetScheduleAssignment.employee_id, TimesheetScheduleAssignment.valid_from
    )
    if employee_id is not None:
        query = query.where(TimesheetScheduleAssignment.employee_id == employee_id)
    async with session_scope() as session:
        rows = await session.scalars(query)
        return [AssignmentRead.model_validate(item) for item in rows]


def _not_found(message: str) -> AppError:
    return AppError(code=ERR_TIMESHEET_NOT_FOUND, message=message, status_code=404)
