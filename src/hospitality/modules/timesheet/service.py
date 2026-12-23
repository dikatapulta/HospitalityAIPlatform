"""Сервис модуля timesheet: работники табеля и номера в терминале (spec 0096 §4, §6).

Всё — в контексте тенанта (P-4): чужого отеля сервис не видит, RLS это дублирует. Права
(`timesheet_access`, spec 0096 §8) проверяет вызывающий — кабинет (#1477); сервис пишет,
кто действовал, где это часть данных (`mapped_by_id`).

Номер в терминале уникален в отеле: сопоставить занятый номер с другим работником нельзя
(ERR-TIMESHEET-006) — сначала снять прежнее сопоставление. Тот же номер к тому же
работнику — не операция (P-8). Отметки сопоставление не трогает: связь живёт в
`timesheet_clock_ids`, а несопоставленный номер виден в `list_unmapped_clock_ids`.
Сопоставление и его снятие пересчитывают дни работника за срок отметок номера той же
транзакцией (`days.recalculate_number`).

В логах — id и счётчики: ФИО, табельные номера и номера в терминале — PII (spec 0096 §8).
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.days import recalculate_number
from hospitality.modules.timesheet.errors import (
    ERR_TIMESHEET_NOT_FOUND,
    ERR_TIMESHEET_NUMBER_TAKEN,
)
from hospitality.modules.timesheet.models import (
    TimesheetClockId,
    TimesheetEmployee,
    TimesheetPunch,
)
from hospitality.modules.timesheet.schemas import (
    ClockIdRead,
    ClockUserId,
    EmployeeCreate,
    EmployeeFields,
    EmployeeRead,
    UnmappedClockId,
)
from hospitality.platform.models import TenantMembership
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)


async def add_employee(data: EmployeeCreate) -> EmployeeRead:
    """Завести работника табеля; табельный номер занят — ERR-TIMESHEET-006."""
    await _require_member(data.user_id)
    now = utc_now()
    async with session_scope() as session:
        employee_id = await session.scalar(
            insert(TimesheetEmployee)
            .values(
                id=uuid.uuid4(),
                tenant_id=current_tenant_id(),
                created_at=now,
                updated_at=now,
                **data.model_dump(),
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "personnel_number"])
            .returning(TimesheetEmployee.id)
        )
        if employee_id is None:
            raise AppError(
                code=ERR_TIMESHEET_NUMBER_TAKEN,
                message="This personnel number already belongs to another employee",
                status_code=409,
            )
        employee = await _employee(session, employee_id)
        read = await _read(session, employee)
    logger.info("timesheet.employee_added", employee_id=str(employee_id))
    return read


async def update_employee(employee_id: uuid.UUID, data: EmployeeFields) -> EmployeeRead:
    """Поправить карточку работника; табельный номер — ключ сопоставления, он не меняется."""
    await _require_member(data.user_id)
    async with session_scope() as session:
        employee = await _employee(session, employee_id)
        for field, value in data.model_dump().items():
            setattr(employee, field, value)
        await session.flush()
        read = await _read(session, employee)
    logger.info("timesheet.employee_updated", employee_id=str(employee_id))
    return read


async def get_employee(employee_id: uuid.UUID) -> EmployeeRead:
    async with session_scope() as session:
        return await _read(session, await _employee(session, employee_id))


async def list_employees() -> list[EmployeeRead]:
    """Работники отеля по ФИО, с номерами в терминале."""
    async with session_scope() as session:
        employees = (
            await session.scalars(
                select(TimesheetEmployee).order_by(
                    TimesheetEmployee.full_name, TimesheetEmployee.personnel_number
                )
            )
        ).all()
        numbers = await _clock_ids_by_employee(session)
    return [
        EmployeeRead.model_validate(employee).model_copy(
            update={"clock_user_ids": numbers.get(employee.id, ())}
        )
        for employee in employees
    ]


async def map_clock_id(
    clock_user_id: str, employee_id: uuid.UUID | None, *, actor_user_id: uuid.UUID | None
) -> ClockIdRead:
    """«Сопоставить» номер с работником или отметить «Не работник» (`employee_id` None).

    Номер уже сопоставлен с другим — ERR-TIMESHEET-006; с тем же — прежняя строка (P-8).
    """
    number = ClockUserId(value=clock_user_id).value
    async with session_scope() as session:
        if employee_id is not None:
            await _employee(session, employee_id)
        inserted = await session.scalar(
            insert(TimesheetClockId)
            .values(
                id=uuid.uuid4(),
                tenant_id=current_tenant_id(),
                clock_user_id=number,
                employee_id=employee_id,
                mapped_by_id=actor_user_id,
                mapped_at=utc_now(),
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "clock_user_id"])
            .returning(TimesheetClockId.id)
        )
        # Строка есть всегда: вставлена сейчас или была до нас.
        row = (
            await session.scalars(
                select(TimesheetClockId).where(TimesheetClockId.clock_user_id == number)
            )
        ).one()
        if row.employee_id != employee_id:
            raise AppError(
                code=ERR_TIMESHEET_NUMBER_TAKEN,
                message="This terminal number is already mapped; unmap it first",
                status_code=409,
            )
        read = ClockIdRead.model_validate(row)
        if inserted is not None and employee_id is not None:
            await recalculate_number(session, number, employee_id)
    logger.info(
        "timesheet.clock_id_mapped",
        employee_id=str(employee_id) if employee_id is not None else None,
        actor_user_id=str(actor_user_id) if actor_user_id is not None else None,
    )
    return read


async def unmap_clock_id(clock_user_id: str) -> bool:
    """Снять сопоставление номера: его отметки снова ждут сопоставления. Не было — False."""
    number = ClockUserId(value=clock_user_id).value
    async with session_scope() as session:
        removed = (
            await session.execute(
                delete(TimesheetClockId)
                .where(TimesheetClockId.clock_user_id == number)
                .returning(TimesheetClockId.id, TimesheetClockId.employee_id)
            )
        ).first()
        if removed is not None and removed.employee_id is not None:
            await recalculate_number(session, number, removed.employee_id)
    if removed is not None:
        logger.info("timesheet.clock_id_unmapped", mapping_id=str(removed.id))
    return removed is not None


async def list_not_employee_clock_ids() -> list[str]:
    """Номера, отмеченные «Не работник», по возрастанию: ошибочную отметку снимает
    `unmap_clock_id`, и номер снова ждёт сопоставления."""
    async with session_scope() as session:
        numbers = await session.scalars(
            select(TimesheetClockId.clock_user_id)
            .where(TimesheetClockId.employee_id.is_(None))
            .order_by(TimesheetClockId.clock_user_id)
        )
        return list(numbers)


async def list_unmapped_clock_ids() -> list[UnmappedClockId]:
    """Номера с отметками, но без сопоставления — сначала те, у кого отметки раньше."""
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(
                    TimesheetPunch.clock_user_id,
                    func.count(),
                    func.min(TimesheetPunch.punched_at),
                )
                .outerjoin(
                    TimesheetClockId,
                    TimesheetClockId.clock_user_id == TimesheetPunch.clock_user_id,
                )
                .where(TimesheetClockId.id.is_(None))
                .group_by(TimesheetPunch.clock_user_id)
                .order_by(func.min(TimesheetPunch.punched_at), TimesheetPunch.clock_user_id)
            )
        ).all()
    return [
        UnmappedClockId(clock_user_id=number, punches=count, first_punched_at=first)
        for number, count, first in rows
    ]


async def _employee(session: AsyncSession, employee_id: uuid.UUID) -> TimesheetEmployee:
    employee = await session.get(TimesheetEmployee, employee_id)
    if employee is None:
        raise AppError(
            code=ERR_TIMESHEET_NOT_FOUND,
            message=f"Employee {employee_id} not found",
            status_code=404,
        )
    return employee


async def _read(session: AsyncSession, employee: TimesheetEmployee) -> EmployeeRead:
    numbers = await session.scalars(
        select(TimesheetClockId.clock_user_id)
        .where(TimesheetClockId.employee_id == employee.id)
        .order_by(TimesheetClockId.clock_user_id)
    )
    return EmployeeRead.model_validate(employee).model_copy(
        update={"clock_user_ids": tuple(numbers)}
    )


async def _clock_ids_by_employee(session: AsyncSession) -> dict[uuid.UUID, tuple[str, ...]]:
    rows = await session.execute(
        select(TimesheetClockId.employee_id, TimesheetClockId.clock_user_id)
        .where(TimesheetClockId.employee_id.is_not(None))
        .order_by(TimesheetClockId.clock_user_id)
    )
    numbers: dict[uuid.UUID, list[str]] = {}
    for employee_id, number in rows:
        if employee_id is not None:  # «не работник» отобран запросом; ветка — для типов
            numbers.setdefault(employee_id, []).append(number)
    return {employee_id: tuple(found) for employee_id, found in numbers.items()}


async def _require_member(user_id: uuid.UUID | None) -> None:
    """Связь с учёткой — только с сотрудником этого отеля: чужая учётка — ERR-TIMESHEET-001."""
    if user_id is None:
        return
    async with platform_session_scope() as session:
        member = await session.scalar(
            select(TenantMembership.id).where(
                TenantMembership.user_id == user_id,
                TenantMembership.tenant_id == current_tenant_id(),
            )
        )
    if member is None:
        raise AppError(
            code=ERR_TIMESHEET_NOT_FOUND,
            message=f"User {user_id} is not a member of this hotel",
            status_code=404,
        )
