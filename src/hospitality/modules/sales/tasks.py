"""Задачи «Продаж» (spec 0098 §8, #1514): «Поставить задачу», «Готово», «Мои дела», первый ответ.

Задачу рукой ставит тот, кто ведёт отдел (`work`): себе — всегда, другому сотруднику отдела —
с `assign`. Срок — день и время отеля; без времени — к концу рабочего дня; в прошлом —
ERR-SALES-007. Задачи правил ставит проход воркера и подписчики событий (`task_rules.py`).

«Мои дела» — на сегодня и просроченные: свои, замещаемого (spec 0108 §4: запросы остаются за
отсутствующим, дела идут заместителю — «за {кого}») и, у кого `assign`, задачи отдела без
исполнителя. Закрыть задачу может исполнитель, его заместитель и руководитель отдела; повтор
«Готово» ничего не меняет (P-8). В логах — id, правило, отдел; текста задачи нет (ПД).

Первый ответ (§7): «Ответил клиенту» ставит время первого ответа один раз, учитывает метрику
`sales_first_reply_seconds` в рабочих секундах отдела и закрывает задачи «Ответить клиенту»
и «Без ответственного» запроса. Исходящее письмо почты отдела (#1516) зовёт тот же
`mark_first_reply`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Final

from sqlalchemy import ColumnElement, and_, false, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    acting,
    forbidden,
    hotel_today,
    load_inquiry,
    lock_row,
    not_found,
    require,
    require_any_edit,
    sales_config,
)
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.models import OUTBOUND_SOURCES, SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.task_schemas import (
    MANUAL_LABEL,
    MyTasks,
    TaskCreate,
    TaskRead,
    rule_label,
)
from hospitality.modules.sales.working_time import day_end, working_seconds
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.staff_sales_access import (
    list_member_sales_access,
    load_member_sales_access,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_first_reply
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_LIST_LIMIT: Final = 300
# Задачи, которые первый ответ делает ненужными.
_REPLY_RULES: Final = (TaskRule.FIRST_REPLY, TaskRule.UNASSIGNED)


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


def task_label(row: SalesTask) -> str:
    """Надпись задачи: ручная — слова сотрудника, правила — надпись правила."""
    if row.rule is TaskRule.MANUAL:
        return row.text or MANUAL_LABEL
    return rule_label(row.rule, row.rule_key)


def _behalf(actor: SalesActor, row: SalesTask) -> uuid.UUID | None:
    """За кого заместитель видит задачу: исполнитель — отсутствующий, кого он замещает."""
    if row.assignee_user_id is None or row.assignee_user_id == actor.user_id:
        return None
    return next(
        (
            grant.absent_user_id
            for grant in actor.deputy_for
            if grant.absent_user_id == row.assignee_user_id
            and SalesPermission.WORK in grant.permissions
            and (row.department is None or grant.department is row.department)
        ),
        None,
    )


def _heads_department(actor: SalesActor, department: SalesDepartment | None) -> bool:
    if department is None:
        return any(actor.can(SalesPermission.ASSIGN, d) for d in SalesDepartment)
    return actor.can(SalesPermission.ASSIGN, department)


def closable(actor: SalesActor, row: SalesTask) -> bool:
    return (
        row.assignee_user_id == actor.user_id
        or _behalf(actor, row) is not None
        or _heads_department(actor, row.department)
    )


def read_task(
    actor: SalesActor, row: SalesTask, number: int | None, now: datetime, label: str | None = None
) -> TaskRead:
    return TaskRead(
        id=row.id,
        rule=row.rule,
        label=label or task_label(row),
        department=row.department,
        inquiry_id=row.inquiry_id,
        inquiry_number=number,
        client_id=row.client_id,
        assignee_user_id=row.assignee_user_id,
        due_at=row.due_at,
        done_at=row.done_at,
        overdue=row.done_at is None and row.due_at < now,
        behalf_of=_behalf(actor, row),
        closable=row.done_at is None and closable(actor, row),
    )


def task_due(due_on: date, due_time: time | None, config: TenantConfig, now: datetime) -> datetime:
    """Срок задачи. Без времени — конец рабочего дня, а когда он сегодня уже прошёл — конец
    дня отеля: задача «на сегодня» вечером не должна получать отказ «срок в прошлом».
    Тот же срок у обещания из записи общения (`notes.py`)."""
    if due_time is not None:
        return datetime.combine(due_on, due_time, tzinfo=config.tzinfo)
    due = datetime.combine(due_on, config.sales.working_hours.end_time, tzinfo=config.tzinfo)
    if due < now:
        due = max(due, day_end(due_on, config.tzinfo) - timedelta(minutes=1))
    return due


async def _department_of(
    session: AsyncSession, actor: SalesActor, data: TaskCreate
) -> tuple[SalesDepartment, int | None]:
    if data.inquiry_id is not None:
        inquiry = await load_inquiry(session, actor, data.inquiry_id, edit=True)
        return inquiry.department, inquiry.number
    if data.client_id is not None:
        require_any_edit(actor)
    if data.department is not None:
        require(actor, SalesPermission.WORK, data.department)
        return data.department, None
    editable = [d for d in SalesDepartment if actor.can_edit(d)]
    if not editable:
        raise forbidden("Sales access does not allow work")
    assignee = data.assignee_user_id
    if assignee is not None and assignee != actor.user_id and len(editable) > 1:
        # Задача другому без запроса и отдела: отдел, где автор назначает, а исполнитель
        # работает, — иначе руководитель двух отделов получал 422 по первому из них.
        access = await load_member_sales_access(assignee, current_tenant_id())
        for department in editable:
            if actor.can(SalesPermission.ASSIGN, department) and (
                access is not None and access.can_edit(department)
            ):
                return department, None
    return editable[0], None


async def create_task(actor: SalesActor, data: TaskCreate) -> TaskRead:
    """«Поставить задачу». Другому — `assign` в отделе и исполнитель ведёт отдел (иначе 422)."""
    config = await sales_config(actor)
    now = utc_now()
    due_at = task_due(data.due_on, data.due_time, config, now)
    if due_at < now:
        raise AppError(code=ERR_SALES_DUE_DATE_PAST, message="Due in the past", status_code=422)
    async with session_scope() as session:
        department, number = await _department_of(session, actor, data)
        if data.client_id is not None and await session.get(SalesClient, data.client_id) is None:
            raise not_found("Client")
        assignee = data.assignee_user_id or actor.user_id
        if assignee != actor.user_id:
            require(actor, SalesPermission.ASSIGN, department)
            access = await list_member_sales_access(current_tenant_id())
            if assignee not in access or not access[assignee].can_edit(department):
                raise _invalid("Assignee does not work in this department")
        behalf = acting(actor, department)["on_behalf_of_user_id"]
        row = SalesTask(
            rule=TaskRule.MANUAL,
            department=department,
            inquiry_id=data.inquiry_id,
            client_id=data.client_id,
            assignee_user_id=assignee,
            text=data.text,
            due_at=due_at,
            created_by_user_id=actor.user_id,
            on_behalf_of_user_id=uuid.UUID(behalf) if behalf else None,
        )
        session.add(row)
        await session.flush()
        read = read_task(actor, row, number, now)
    logger.info(
        "sales.task_created",
        task_id=str(read.id),
        rule=read.rule.value,
        department=department.value,
        inquiry_id=str(data.inquiry_id) if data.inquiry_id else None,
        **acting(actor, department),
    )
    return read


async def complete_task(actor: SalesActor, task_id: uuid.UUID) -> TaskRead:
    """«Готово»: исполнитель, его заместитель или руководитель отдела; иначе 006, чужой
    отдел — 001. Закрытая — повтор без изменений."""
    await sales_config(actor)
    now = utc_now()
    async with session_scope() as session:
        await lock_row(session, SalesTask.id, task_id)
        row = await session.get(SalesTask, task_id)
        if row is None or (row.department is not None and not actor.can_view(row.department)):
            raise not_found("Task")
        if row.department is None and not actor.access.has_any:
            raise not_found("Task")
        number = (
            await session.scalar(
                select(SalesInquiry.number).where(SalesInquiry.id == row.inquiry_id)
            )
            if row.inquiry_id is not None
            else None
        )
        if row.done_at is not None:
            return read_task(actor, row, number, now)
        if not closable(actor, row):
            raise forbidden("Only the assignee, a deputy or a head closes the task")
        row.done_at = now
        row.done_by_user_id = actor.user_id
        read = read_task(actor, row, number, now)
    logger.info(
        "sales.task_done",
        task_id=str(task_id),
        rule=read.rule.value,
        **acting(actor, read.department),
    )
    return read


def _mine(actor: SalesActor) -> list[ColumnElement[bool]]:
    """Условие «моё» для выборки: своё, замещаемого, задачи руководителю моего отдела."""
    absent = {
        grant.absent_user_id
        for grant in actor.deputy_for
        if SalesPermission.WORK in grant.permissions
    }
    conditions: list[ColumnElement[bool]] = [
        SalesTask.assignee_user_id.in_({actor.user_id, *absent})
    ]
    heads = [d for d in SalesDepartment if actor.can(SalesPermission.ASSIGN, d)]
    if heads:
        conditions.append(
            and_(
                SalesTask.assignee_user_id.is_(None),
                or_(SalesTask.department.in_(heads), SalesTask.department.is_(None)),
            )
        )
    return conditions


async def list_my_tasks(actor: SalesActor) -> MyTasks:
    """«Мои дела»: открытые со сроком до конца сегодняшнего дня отеля."""
    config = await sales_config(actor)
    now = utc_now()
    until = day_end(hotel_today(config), config.tzinfo)
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(SalesTask, SalesInquiry.number)
                .outerjoin(SalesInquiry, SalesInquiry.id == SalesTask.inquiry_id)
                .where(
                    SalesTask.done_at.is_(None),
                    SalesTask.due_at < until,
                    or_(false(), *_mine(actor)),
                )
                .order_by(SalesTask.due_at)
                .limit(_LIST_LIMIT)
            )
        ).all()
    reads = [
        read_task(actor, row, number, now)
        for row, number in rows
        if row.department is None or actor.can_view(row.department)
    ]
    return MyTasks(
        overdue=[read for read in reads if read.overdue],
        today=[read for read in reads if not read.overdue],
    )


async def list_subject_tasks(
    actor: SalesActor,
    *,
    inquiry_id: uuid.UUID | None = None,
    client_id: uuid.UUID | None = None,
) -> list[TaskRead]:
    """Открытые задачи карточки запроса или клиента — любой срок."""
    await sales_config(actor)
    now = utc_now()
    async with session_scope() as session:
        number: int | None = None
        if inquiry_id is not None:
            number = (await load_inquiry(session, actor, inquiry_id)).number
            condition = SalesTask.inquiry_id == inquiry_id
        elif client_id is not None:
            condition = SalesTask.client_id == client_id
        else:
            return []
        rows: Sequence[SalesTask] = list(
            await session.scalars(
                select(SalesTask)
                .where(condition, SalesTask.done_at.is_(None))
                .order_by(SalesTask.due_at)
                .limit(_LIST_LIMIT)
            )
        )
    return [
        read_task(actor, row, number, now)
        for row in rows
        if row.department is None or actor.can_view(row.department)
    ]


async def mark_first_reply(
    session: AsyncSession,
    row: SalesInquiry,
    at: datetime,
    config: TenantConfig,
    *,
    by_user_id: uuid.UUID | None,
) -> bool:
    """Первый ответ запроса — один раз: время, метрика, задачи ответа закрыты. False — ответ
    уже был. Строка запроса — под блокировкой вызывающего."""
    if row.first_reply_at is not None:
        return False
    row.first_reply_at = at
    if row.source not in OUTBOUND_SOURCES:
        hours = config.sales.working_hours
        record_sales_first_reply(
            row.department.value, working_seconds(row.received_at, at, hours, config.tzinfo)
        )
    await session.execute(
        update(SalesTask)
        .where(
            SalesTask.inquiry_id == row.id,
            SalesTask.rule.in_(_REPLY_RULES),
            SalesTask.done_at.is_(None),
        )
        .values(done_at=at, done_by_user_id=by_user_id)
    )
    return True


async def record_first_reply(actor: SalesActor, inquiry_id: uuid.UUID) -> bool:
    """«Ответил клиенту» — по телефону, в мессенджере, письмом не из раздела (`work`).
    Повтор ничего не меняет: False."""
    config = await sales_config(actor)
    now = utc_now()
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        marked = await mark_first_reply(session, row, now, config, by_user_id=actor.user_id)
        department = row.department
    if marked:
        logger.info(
            "sales.first_reply_recorded",
            inquiry_id=str(inquiry_id),
            department=department.value,
            **acting(actor, department),
        )
    return marked
