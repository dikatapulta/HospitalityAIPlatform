"""Тариф отеля данными (spec 0097 §2.2, ADR-029, NG-7, P-11).

Записи не правятся (право UPDATE отозвано миграцией 0101): смена тарифа — новая запись с
первого числа месяца. Начать её раньше текущего месяца отеля нельзя — иначе прошлый месяц
пересчитался бы задним числом. Вызывается внутри `tenant_context` (P-4).
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.billing.models import BillingPlan
from hospitality.modules.billing.periods import month_start, refuse_month, window_in
from hospitality.modules.billing.schemas import BillingPlanCreate, BillingPlanRead
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def add_plan(plan: BillingPlanCreate) -> BillingPlanRead:
    """Записать тариф с `plan.starts_on`; раньше текущего месяца отеля — ERR-BILLING-002."""
    async with session_scope() as session:
        window = await window_in(session, plan.starts_on)
        current_month = month_start(window.hotel_today)
        if plan.starts_on < current_month:
            raise refuse_month(
                f"Тариф с {plan.starts_on:%Y-%m} начался бы в прошлом: прошлые месяцы не "
                f"пересчитываются. Самое раннее — {current_month:%Y-%m}."
            )
        row = BillingPlan(**plan.model_dump())
        session.add(row)
        await session.flush()
        saved = BillingPlanRead.model_validate(row)
    logger.info("billing_plan_added", plan_id=str(saved.id), starts_on=saved.starts_on.isoformat())
    return saved


async def list_plans() -> list[BillingPlanRead]:
    """Все тарифы отеля: новые сверху (по дате начала, затем по времени записи)."""
    async with session_scope() as session:
        rows = await session.scalars(
            select(BillingPlan).order_by(
                BillingPlan.starts_on.desc(), BillingPlan.created_at.desc()
            )
        )
        return [BillingPlanRead.model_validate(row) for row in rows]


async def plan_for_month(month: date) -> BillingPlanRead | None:
    async with session_scope() as session:
        return await plan_in(session, month)


async def plan_in(session: AsyncSession, month: date) -> BillingPlanRead | None:
    """Тариф месяца: последняя запись с `starts_on` не позже него; нет — `None`."""
    row = await session.scalar(
        select(BillingPlan)
        .where(BillingPlan.starts_on <= month)
        .order_by(BillingPlan.starts_on.desc(), BillingPlan.created_at.desc())
        .limit(1)
    )
    return None if row is None else BillingPlanRead.model_validate(row)
