"""Отметки шагов запроса (spec 0098 §4, §5): поставить и снять.

Набор и порядок отметок — `steps.STEPS_BY_KIND`; отметка не из набора вида — 002. Порядок не
навязывается: договор бывает подписан раньше счёта, а отметку забыли поставить вовремя. Жёсткие
правила: «Цена утверждена» ставит и снимает только сотрудник с полномочием `approve_price` (006,
`steps.STEP_PERMISSIONS`); при `group_price_needs_approval` предложение группе без неё не
отправить (003); без действующей отметки «Проверено в PMS» — тоже (009, spec 0098 §5).
Повтор отметки — та же отметка без изменений (P-8); исправить значение — снять и поставить
заново.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_AVAILABILITY_UNCHECKED,
    ERR_SALES_PRICE_NOT_APPROVED,
    invalid_transition,
    load_inquiry,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.availability import availability_current
from hospitality.modules.sales.events import SalesMilestoneMarked
from hospitality.modules.sales.models import InquiryKind, SalesMilestone
from hospitality.modules.sales.schemas import InquiryRead, MilestoneMark, SalesActor
from hospitality.modules.sales.service import build_read
from hospitality.modules.sales.steps import STEP_PERMISSIONS, STEPS_BY_KIND, MilestoneKey
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def mark_milestone(
    actor: SalesActor, inquiry_id: uuid.UUID, mark: MilestoneMark
) -> InquiryRead:
    """Поставить отметку шага открытого запроса."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        if mark.key not in STEPS_BY_KIND[row.kind]:
            raise invalid_transition(f"{mark.key.value} is not a step of {row.kind.value}")
        permission = STEP_PERMISSIONS.get(mark.key, SalesPermission.WORK)
        on_behalf_of = require(actor, permission, row.department)
        existing = await session.scalar(
            select(SalesMilestone).where(
                SalesMilestone.inquiry_id == row.id, SalesMilestone.key == mark.key.value
            )
        )
        if existing is not None:
            return await build_read(session, actor, row)
        if (
            row.kind is InquiryKind.GROUP
            and mark.key is MilestoneKey.OFFER_SENT
            and config.sales.group_price_needs_approval
            and not await _is_marked(session, row.id, MilestoneKey.PRICE_APPROVED)
        ):
            raise AppError(
                code=ERR_SALES_PRICE_NOT_APPROVED,
                message="Group price is not approved by the head of the department",
                status_code=409,
            )
        if (
            row.kind is InquiryKind.GROUP
            and mark.key is MilestoneKey.OFFER_SENT
            and not await availability_current(session, row)
        ):
            raise AppError(
                code=ERR_SALES_AVAILABILITY_UNCHECKED,
                message="Room availability is not checked in PMS for this calculation",
                status_code=409,
            )
        session.add(
            SalesMilestone(
                inquiry_id=row.id,
                key=mark.key.value,
                value=mark.value,
                marked_by_user_id=actor.user_id,
            )
        )
        await session.flush()
        await publish(session, SalesMilestoneMarked(inquiry_id=row.id, key=mark.key.value))
        read = await build_read(session, actor, row)
    logger.info(
        "sales.milestone_marked",
        inquiry_id=str(inquiry_id),
        key=mark.key.value,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(on_behalf_of) if on_behalf_of else None,
    )
    return read


async def unmark_milestone(
    actor: SalesActor, inquiry_id: uuid.UUID, key: MilestoneKey
) -> InquiryRead:
    """Снять отметку открытого запроса (ошибка или исправление значения); «Цена утверждена» —
    только с полномочием `approve_price`. Нет отметки — без изменений."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        on_behalf_of = require(
            actor, STEP_PERMISSIONS.get(key, SalesPermission.WORK), row.department
        )
        existing = await session.scalar(
            select(SalesMilestone).where(
                SalesMilestone.inquiry_id == row.id, SalesMilestone.key == key.value
            )
        )
        if existing is not None:
            await session.delete(existing)
            await session.flush()
        read = await build_read(session, actor, row)
    if existing is not None:
        logger.info(
            "sales.milestone_unmarked",
            inquiry_id=str(inquiry_id),
            key=key.value,
            actor_user_id=str(actor.user_id),
            on_behalf_of_user_id=str(on_behalf_of) if on_behalf_of else None,
        )
    return read


async def _is_marked(session: AsyncSession, inquiry_id: uuid.UUID, key: MilestoneKey) -> bool:
    found = await session.scalar(
        select(SalesMilestone.id).where(
            SalesMilestone.inquiry_id == inquiry_id, SalesMilestone.key == key.value
        )
    )
    return found is not None
