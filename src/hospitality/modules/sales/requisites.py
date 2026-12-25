"""Реквизиты клиента для счёта (spec 0098 §3, spec 0100 §5, spec 0108 §3).

Реквизиты — у клиента, а не у проживания: счёт идёт плательщику сделки, у банкета номера нет.
Правит и отмечает «Проверено бухгалтером» сотрудник с полномочием `transfer_accounting`
(сотрудник отдела, руководитель, бухгалтер); видит ещё и любой, кто ведёт отдел. Правка поля
снимает проверку: в 1С уходят только проверенные реквизиты (spec 0100 §5). Повтор тех же
значений ничего не меняет (P-8). В логах — id, без адреса и счёта: у частного заказчика ИИК — ПД.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    forbidden,
    invalid_transition,
    lock_row,
    require_any,
    sales_config,
)
from hospitality.modules.sales.client_models import SalesClient, SalesClientRequisites
from hospitality.modules.sales.client_schemas import RequisitesInput, RequisitesRead
from hospitality.modules.sales.clients import load_client
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def _row(session: AsyncSession, client_id: uuid.UUID) -> SalesClientRequisites | None:
    return await session.scalar(
        select(SalesClientRequisites).where(SalesClientRequisites.client_id == client_id)
    )


def _can_read(actor: SalesActor) -> bool:
    return any(
        actor.can(permission, department)
        for permission in (SalesPermission.WORK, SalesPermission.TRANSFER_ACCOUNTING)
        for department in SalesDepartment
    )


async def get_client_requisites(actor: SalesActor, client_id: uuid.UUID) -> RequisitesRead | None:
    """Реквизиты клиента; не внесены — None. «Смотрит» их не видит (006)."""
    await sales_config(actor)
    if not _can_read(actor):
        raise forbidden("Sales access does not show requisites")
    async with session_scope() as session:
        await load_client(session, client_id)
        row = await _row(session, client_id)
        return None if row is None else RequisitesRead.model_validate(row)


async def set_client_requisites(
    actor: SalesActor, client_id: uuid.UUID, data: RequisitesInput
) -> RequisitesRead:
    """Внести или заменить реквизиты целиком; изменённые — снова «Не проверено»."""
    await sales_config(actor)
    require_any(actor, SalesPermission.TRANSFER_ACCOUNTING)
    values = data.model_dump()
    async with session_scope() as session:
        await lock_row(session, SalesClient.id, client_id)
        client = await load_client(session, client_id)
        row = await _row(session, client_id)
        if row is not None and all(getattr(row, k) == v for k, v in values.items()):
            return RequisitesRead.model_validate(row)
        client.anonymized_at = None  # реквизиты частного заказчика — снова ПД под сроком
        if row is None:
            row = SalesClientRequisites(client_id=client_id)
            session.add(row)
        for field, value in values.items():
            setattr(row, field, value)
        row.verified_at = None
        row.verified_by_user_id = None
        row.updated_by_user_id = actor.user_id
        row.updated_at = utc_now()
        await session.flush()
        read = RequisitesRead.model_validate(row)
    logger.info(
        "sales.client_requisites_set",
        client_id=str(client_id),
        **acting(actor, permission=SalesPermission.TRANSFER_ACCOUNTING),
    )
    return read


async def verify_client_requisites(actor: SalesActor, client_id: uuid.UUID) -> RequisitesRead:
    """«Проверено бухгалтером»: кто и когда. Реквизитов нет — 002; уже проверены — без изменений."""
    await sales_config(actor)
    require_any(actor, SalesPermission.TRANSFER_ACCOUNTING)
    async with session_scope() as session:
        await load_client(session, client_id)
        row = await _row(session, client_id)
        if row is None:
            raise invalid_transition("No requisites yet")
        if row.verified_at is None:
            row.verified_at = utc_now()
            row.verified_by_user_id = actor.user_id
            await session.flush()
            logger.info(
                "sales.client_requisites_verified",
                client_id=str(client_id),
                **acting(actor, permission=SalesPermission.TRANSFER_ACCOUNTING),
            )
        return RequisitesRead.model_validate(row)
