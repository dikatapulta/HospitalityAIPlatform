"""«Передать дела» и проход «ничьих» дел (spec 0108 §4).

Снятие отметки, перевод в другой отдел и стирание учётки открывают в кабинете «Передать дела»:
открытые запросы и клиенты сотрудника — одному преемнику или по списку (`handover`). Передаёт
менеджер отеля или тот, у кого `assign` в отделе запроса. Не передано — ничего не пропадает
молча: проход воркера (`release_orphaned_work`) отпускает открытые запросы менеджера, который
больше не ведёт их отдел по своей отметке (снят, переведён, отключён, стёрт), в «Без
ответственного» строкой передачи без автора, а клиентов — без ответственного. Задачи
руководителю отдела отдаёт задача, которая их вводит (Н-4). Повтор ничего не меняет (P-8).
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog
from sqlalchemy import select, update

from hospitality.modules.sales.access import forbidden, invalid_transition, load_config, not_found
from hospitality.modules.sales.assignment import clean_note, write_handover
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.exports import list_exports
from hospitality.modules.sales.handover_schemas import (
    HandoverDone,
    HandoverInquiry,
    HandoverPlan,
    HandoverPreview,
)
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.service import check_manager
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.platform.config import list_configured_tenant_ids, load_tenant_config
from hospitality.platform.sales_access import SalesAccess, SalesDepartment, SalesPermission
from hospitality.platform.staff_sales_access import list_member_sales_access
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

ERR_SALES_RELEASE_FAILED: Final = "ERR-SALES-036"


def _departments(actor: SalesActor) -> frozenset[SalesDepartment]:
    """Отделы, где действующий вправе передавать чужие дела; пусто — 006."""
    if actor.hotel_manager:
        return frozenset(SalesDepartment)
    return frozenset(d for d in SalesDepartment if actor.access.has(SalesPermission.ASSIGN, d))


async def _section(actor: SalesActor) -> frozenset[SalesDepartment]:
    await load_config()
    if not (actor.access.has_any or actor.hotel_manager):
        raise not_found("Sales section")
    departments = _departments(actor)
    if not departments:
        raise forbidden("Handover needs assign or the hotel manager")
    return departments


async def _open_inquiries(
    user_id: uuid.UUID, departments: frozenset[SalesDepartment]
) -> list[SalesInquiry]:
    async with session_scope() as session:
        return list(
            await session.scalars(
                select(SalesInquiry)
                .where(
                    SalesInquiry.manager_user_id == user_id,
                    SalesInquiry.department.in_(departments),
                    SalesInquiry.status.not_in(FINAL_STATUSES),
                )
                .order_by(SalesInquiry.number)
            )
        )


async def handover_preview(actor: SalesActor, user_id: uuid.UUID) -> HandoverPreview:
    """Что держит сотрудник — список «Передать дела» с его выгрузками за 30 дней."""
    departments = await _section(actor)
    inquiries = await _open_inquiries(user_id, departments)
    async with session_scope() as session:
        client_ids = list(
            await session.scalars(
                select(SalesClient.id)
                .where(SalesClient.manager_user_id == user_id)
                .order_by(SalesClient.name)
            )
        )
    return HandoverPreview(
        user_id=user_id,
        inquiries=[
            HandoverInquiry(
                id=row.id,
                number=row.number,
                department=row.department,
                kind=row.kind,
                status=row.status,
            )
            for row in inquiries
        ],
        client_ids=client_ids,
        exports=await list_exports(user_id),
    )


async def handover(actor: SalesActor, user_id: uuid.UUID, plan: HandoverPlan) -> HandoverDone:
    """Передать открытые запросы и клиентов сотрудника по плану — одной транзакцией. Преемник
    обязан вести отдел запроса (иначе 422, ничего не передано); запрос не из списка
    сотрудника или сменивший руки тем временем — 002."""
    departments = await _section(actor)
    note = clean_note(plan.note)
    if user_id in {plan.successor_user_id, *(item.to_user_id for item in plan.items)}:
        raise invalid_transition("The successor is the leaving employee")
    by_id = {row.id: row for row in await _open_inquiries(user_id, departments)}
    targets = {inquiry_id: plan.successor_user_id for inquiry_id in by_id}
    for item in plan.items:
        if item.inquiry_id not in by_id:
            raise invalid_transition("The inquiry is not among the employee's open work")
        targets[item.inquiry_id] = item.to_user_id
    for inquiry_id, target in targets.items():
        if target is not None:
            await check_manager(target, by_id[inquiry_id].department)
    async with session_scope() as session:
        rows = await session.scalars(
            select(SalesInquiry)
            .where(SalesInquiry.id.in_(targets), SalesInquiry.status.not_in(FINAL_STATUSES))
            .with_for_update()
        )
        locked = {row.id: row for row in rows if row.manager_user_id == user_id}
        if locked.keys() != targets.keys():
            raise invalid_transition("The employee's work changed meanwhile")
        for inquiry_id, target in targets.items():
            write_handover(session, locked[inquiry_id], target, by_user_id=actor.user_id, note=note)
    transferred = sum(target is not None for target in targets.values())
    unassigned = len(targets) - transferred
    clients = await _hand_over_clients(user_id, plan.successor_user_id)
    logger.info(
        "sales.work_handed_over",
        user_id=str(user_id),
        successor_user_id=str(plan.successor_user_id) if plan.successor_user_id else None,
        transferred=transferred,
        unassigned=unassigned,
        clients=clients,
        with_note=note is not None,
        actor_user_id=str(actor.user_id),
    )
    return HandoverDone(transferred=transferred, unassigned=unassigned, clients=clients)


def _works_anywhere(access: SalesAccess) -> bool:
    return any(access.can_edit(department) for department in SalesDepartment)


async def _hand_over_clients(user_id: uuid.UUID, successor: uuid.UUID | None) -> int:
    """Клиенты общие для отделов: преемник — если он ведёт хоть один отдел, иначе никто."""
    if successor is not None:
        access = await list_member_sales_access(current_tenant_id())
        if not _works_anywhere(access.get(successor, SalesAccess())):
            successor = None
    async with session_scope() as session:
        result = await session.execute(
            update(SalesClient)
            .where(SalesClient.manager_user_id == user_id)
            .values(manager_user_id=successor)
        )
    return int(getattr(result, "rowcount", 0) or 0)


async def release_orphaned_work() -> int:
    """Проход воркера: «ничьи» запросы — в «Без ответственного», клиенты — без ответственного.
    Сбой отеля — ERROR ERR-SALES-036, остальные отели идут. Вернуть число отпущенных запросов."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        released = 0
        for tenant_id in tenant_ids:
            try:
                with tenant_context(tenant_id):
                    released += await _release_for_tenant()
            except Exception:
                logger.error(
                    "sales.release_failed",
                    error_code=ERR_SALES_RELEASE_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
        return released


async def _release_for_tenant() -> int:
    async with session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    if not config.sales_enabled:
        return 0
    access = await list_member_sales_access(current_tenant_id())

    def works(user_id: uuid.UUID, department: SalesDepartment) -> bool:
        return access.get(user_id, SalesAccess()).can_edit(department)

    released = 0
    async with session_scope() as session:
        rows = await session.scalars(
            select(SalesInquiry)
            .where(
                SalesInquiry.manager_user_id.is_not(None),
                SalesInquiry.status.not_in(FINAL_STATUSES),
            )
            .with_for_update(skip_locked=True)
        )
        for row in rows:
            manager = row.manager_user_id
            if manager is None or works(manager, row.department):
                continue
            write_handover(session, row, None, by_user_id=None)
            released += 1
            logger.info(
                "sales.inquiry_released",
                inquiry_id=str(row.id),
                from_user_id=str(manager),
                department=row.department.value,
            )
        managers = set(
            await session.scalars(
                select(SalesClient.manager_user_id)
                .where(SalesClient.manager_user_id.is_not(None))
                .distinct()
            )
        )
        gone = [
            user_id
            for user_id in managers
            if user_id is not None and not _works_anywhere(access.get(user_id, SalesAccess()))
        ]
        if gone:
            await session.execute(
                update(SalesClient)
                .where(SalesClient.manager_user_id.in_(gone))
                .values(manager_user_id=None)
            )
            logger.info("sales.clients_released", managers=len(gone))
    return released
