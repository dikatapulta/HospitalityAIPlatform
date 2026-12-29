"""Период бюджета и охват чисел (spec 0093 §3).

Таблицы периодов нет: период — дата его первого дня по виду `month` | `quarter` | `year`.
«Сегодня» — по поясу отеля (FOUNDATION §9), в БД — только UTC. Охват — периоды текущего
года с началом не позже текущего, если неистраченное переходит (`carry_over`); иначе текущий
период. На новый год неистраченное не переходит: охват не выходит за 1 января.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from hospitality.platform.budget_config import BudgetPeriod, BudgetSettings
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.shared.db import platform_session_scope, utc_now


@dataclass(frozen=True)
class BudgetScope:
    """Охват чисел: строки журнала и закупки с `first <= period_start <= current`; оплаты без
    закупки — по своей дате, `first <= paid_on <= last_day` (последний день текущего периода)."""

    first: date
    current: date
    last_day: date


def period_start(day: date, period: BudgetPeriod) -> date:
    """Первый день периода, в который попадает `day`."""
    if period is BudgetPeriod.YEAR:
        return date(day.year, 1, 1)
    if period is BudgetPeriod.QUARTER:
        return date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)
    return date(day.year, day.month, 1)


def period_last_day(start: date, period: BudgetPeriod) -> date:
    """Последний день периода, который начинается `start`."""
    months = {BudgetPeriod.YEAR: 12, BudgetPeriod.QUARTER: 3}.get(period, 1)
    month = start.month - 1 + months
    return date(start.year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


def budget_scope(today: date, settings: BudgetSettings) -> BudgetScope:
    current = period_start(today, settings.period)
    first = date(today.year, 1, 1) if settings.carry_over else current
    return BudgetScope(
        first=first, current=current, last_day=period_last_day(current, settings.period)
    )


def hotel_today(config: TenantConfig, moment: datetime | None = None) -> date:
    """День отеля для момента (по умолчанию — сейчас)."""
    return (moment or utc_now()).astimezone(config.tzinfo).date()


async def hotel_config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)
