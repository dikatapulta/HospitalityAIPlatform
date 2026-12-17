"""JSON-действия раздела «Табель» (spec 0096 §6, §8; #1477 PR 1); зовёт `static/timesheet.js`.

Канон — `knowledge_api.py`: CSRF-щит и право на каждом действии, номер в терминале — в теле,
а не в пути (свободная строка до 24 знаков). Право — `timesheet.keeper_action`: отметка
«ведёт табель»; смотрящему — 403, без отметки или с выключенным разделом — 404. Тут же —
кнопки суперадмина «Дать вести табель» и «Снять доступ» в «Сотрудниках»: действие отметки
доступа, а `team_api.py` и так длинный.

Записывает модуль (`modules/timesheet/api.py`), кто действовал — `actor_user_id` там, где это
часть данных. В логах — только id: ФИО, табельные номера и номера терминала — ПД.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable
from datetime import date

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform import staff_superadmin, staff_timesheet_access
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.time_clock import MAX_CLOCK_USER_ID_LENGTH
from hospitality.staff_portal import queue, timesheet
from hospitality.staff_portal.browser import require_json_same_origin

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])


async def _checked[Result](call: Awaitable[Result]) -> Result:
    """Проверка схемы модуля внутри действия — 422, как у тела запроса, а не 500."""
    try:
        return await call
    except ValidationError as error:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message=f"Timesheet input is invalid: {error.error_count()} problem(s)",
            status_code=422,
        ) from None


class EmployeeEditBody(BaseModel):
    """«Изменить»: карточка без табельного номера (ключ сопоставления) и без даты увольнения."""

    model_config = ConfigDict(extra="forbid")

    full_name: str
    position: str | None = None
    department: str | None = None
    hired_on: date | None = None


class DismissalBody(BaseModel):
    """«Уволен с…»; пусто — отметку увольнения снять (ошиблись работником)."""

    model_config = ConfigDict(extra="forbid")

    dismissed_on: date | None


class ClockIdBody(BaseModel):
    """«Сопоставить» (`employee_id`) или «Не работник» (None)."""

    model_config = ConfigDict(extra="forbid")

    clock_user_id: str = Field(min_length=1, max_length=MAX_CLOCK_USER_ID_LENGTH)
    employee_id: uuid.UUID | None = None


class ClockIdUnmapBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clock_user_id: str = Field(min_length=1, max_length=MAX_CLOCK_USER_ID_LENGTH)


class TimesheetAccessBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access: TimesheetAccess | None


@router.post("/timesheet/employees", summary="Табель: добавить работника")
async def add_timesheet_employee(
    request: Request, body: timesheet_api.EmployeeCreate
) -> dict[str, str]:
    staff, _ = await timesheet.keeper_action(request)
    # Связь с учёткой кабинет пока не ставит: поле — для будущего «Мой табель».
    added = await timesheet_api.add_employee(body.model_copy(update={"user_id": None}))
    logger.info(
        "staff.timesheet_employee_added", employee_id=str(added.id), user_id=str(staff.user_id)
    )
    return {"id": str(added.id)}


@router.post("/timesheet/employees/{employee_id}", summary="Табель: изменить работника")
async def update_timesheet_employee(
    request: Request, employee_id: uuid.UUID, body: EmployeeEditBody
) -> dict[str, bool]:
    staff, _ = await timesheet.keeper_action(request)
    current = await timesheet_api.get_employee(employee_id)
    await _checked(_save(current, **body.model_dump()))
    logger.info(
        "staff.timesheet_employee_updated", employee_id=str(employee_id), user_id=str(staff.user_id)
    )
    return {"ok": True}


@router.post(
    "/timesheet/employees/{employee_id}/dismissal", summary="Табель: уволен с даты или отмена"
)
async def set_timesheet_dismissal(
    request: Request, employee_id: uuid.UUID, body: DismissalBody
) -> dict[str, bool]:
    staff, _ = await timesheet.keeper_action(request)
    current = await timesheet_api.get_employee(employee_id)
    await _checked(_save(current, dismissed_on=body.dismissed_on))
    logger.info(
        "staff.timesheet_employee_dismissal",
        employee_id=str(employee_id),
        user_id=str(staff.user_id),
    )
    return {"ok": True}


async def _save(current: timesheet_api.EmployeeRead, **changes: object) -> None:
    """Карточка целиком: поля, которых действие не меняет, — из текущей (связь с учёткой тоже)."""
    fields = {name: getattr(current, name) for name in timesheet_api.EmployeeFields.model_fields}
    fields.update(changes)
    await timesheet_api.update_employee(
        current.id, timesheet_api.EmployeeFields.model_validate(fields)
    )


@router.post("/timesheet/clock-ids", summary="Табель: сопоставить номер терминала")
async def map_timesheet_clock_id(request: Request, body: ClockIdBody) -> dict[str, bool]:
    staff, _ = await timesheet.keeper_action(request)
    await _checked(
        timesheet_api.map_clock_id(
            body.clock_user_id, body.employee_id, actor_user_id=staff.user_id
        )
    )
    return {"ok": True}


@router.post("/timesheet/clock-ids/unmap", summary="Табель: отвязать номер терминала")
async def unmap_timesheet_clock_id(request: Request, body: ClockIdUnmapBody) -> dict[str, bool]:
    await timesheet.keeper_action(request)
    await _checked(timesheet_api.unmap_clock_id(body.clock_user_id))
    return {"ok": True}


@router.post("/timesheet/schedules", summary="Табель: создать график")
async def create_timesheet_schedule(
    request: Request, body: timesheet_api.ScheduleFields
) -> dict[str, str]:
    staff, _ = await timesheet.keeper_action(request)
    created = await timesheet_api.create_schedule(body, actor_user_id=staff.user_id)
    return {"id": str(created.id)}


@router.post("/timesheet/assignments", summary="Табель: назначить график работнику с даты")
async def assign_timesheet_schedule(
    request: Request, body: timesheet_api.AssignmentCreate
) -> dict[str, bool]:
    staff, _ = await timesheet.keeper_action(request)
    await timesheet_api.assign_schedule(body, actor_user_id=staff.user_id)
    return {"ok": True}


@router.post(
    "/team/members/{user_id}/timesheet-access",
    summary="Суперадмин: дать или снять доступ к табелю (spec 0096 §8)",
)
async def set_team_member_timesheet_access(
    request: Request, user_id: uuid.UUID, body: TimesheetAccessBody
) -> dict[str, bool]:
    """Только суперадмин, по приказу отеля: «ведёт табель» или «смотрит», не себе и не
    суперадмину; ведущих — не больше предела отеля (ERR-AUTH-022). Раздел выключен — дать
    нельзя (404), снять можно."""
    require_json_same_origin(request)
    context = await staff_superadmin.require_superadmin(request)
    if body.access is not None and not timesheet.section_on(await queue.tenant_config(context)):
        raise HTTPException(status_code=404)
    await staff_timesheet_access.set_timesheet_access(
        user_id, context.tenant_id, access=body.access, actor=context.actor()
    )
    return {"ok": True}
