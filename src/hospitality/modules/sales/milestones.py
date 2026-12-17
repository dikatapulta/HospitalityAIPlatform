"""Отметки шагов запроса (spec 0098 §4, §5): поставить и снять.

Набор и порядок отметок — `steps.STEPS_BY_KIND`; отметка не из набора вида — 002. Порядок не
навязывается: договор бывает подписан раньше счёта, а отметку забыли поставить вовремя. «Цена
утверждена», «Предложение отправлено» и «Клиент принял предложение» рукой не ставятся и не
снимаются (002): их ведёт переход версии предложения (`quote_flow.py`, spec 0106 §4). Повтор
отметки — та же отметка без изменений (P-8); исправить значение — снять и поставить заново.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.modules.sales.access import (
    invalid_transition,
    load_inquiry,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.events import SalesMilestoneMarked
from hospitality.modules.sales.models import SalesMilestone
from hospitality.modules.sales.schemas import InquiryRead, MilestoneMark, SalesActor
from hospitality.modules.sales.service import build_read
from hospitality.modules.sales.steps import QUOTE_STEPS, STEPS_BY_KIND, MilestoneKey
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.db import session_scope
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def mark_milestone(
    actor: SalesActor, inquiry_id: uuid.UUID, mark: MilestoneMark
) -> InquiryRead:
    """Поставить отметку шага открытого запроса."""
    await sales_config(actor)
    _refuse_quote_step(mark.key)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        if mark.key not in STEPS_BY_KIND[row.kind]:
            raise invalid_transition(f"{mark.key.value} is not a step of {row.kind.value}")
        on_behalf_of = require(actor, SalesPermission.WORK, row.department)
        existing = await session.scalar(
            select(SalesMilestone).where(
                SalesMilestone.inquiry_id == row.id, SalesMilestone.key == mark.key.value
            )
        )
        if existing is not None:
            return await build_read(session, actor, row)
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
    """Снять отметку открытого запроса (ошибка или исправление значения). Нет отметки — без
    изменений."""
    await sales_config(actor)
    _refuse_quote_step(key)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        on_behalf_of = require(actor, SalesPermission.WORK, row.department)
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


def _refuse_quote_step(key: MilestoneKey) -> None:
    if key in QUOTE_STEPS:
        raise invalid_transition(f"{key.value} is set by a quote version, not by hand")
