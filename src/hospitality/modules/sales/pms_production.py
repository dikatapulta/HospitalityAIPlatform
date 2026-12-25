"""Выручка номеров по Opera за месяц — «Сегменты» обзора и сверка плана (spec 0100 §2, #1522).

Отчёт «выручка по источникам» знает весь отель, а план — у отдела продаж. Поэтому с планом
сверяются только сегменты, которые ведёт отдел (`TenantConfig.sales.pms_segments`, `in_plan`);
не отмечен ни один — программа так и говорит, а не сравнивает план со всем отелем. Выручка Opera —
факт прошедших ночей: пока месяц идёт, она меньше «Подтверждено» не потому, что отдел недобрал.

Только отдел номеров и только `finance`, как весь обзор (spec 0108 §3). Месяца нет в отчёте —
`covered=False`: нет данных, а не ноль. Нет отчёта или отель Opera не принимает — None.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date
from decimal import Decimal
from typing import Final

from hospitality.modules.sales.access import forbidden, hotel_today, not_found, sales_config
from hospitality.modules.sales.pms_report_models import PmsReport
from hospitality.modules.sales.pms_reports import opera_port, report_state
from hospitality.modules.sales.pms_schemas import ProductionLine, ProductionRead
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.sales_config import SalesPmsLabel
from hospitality.shared.ports.pms_sales import PmsProductionRow
from hospitality.shared.tenancy import current_tenant_id

_ZERO: Final = Decimal(0)


async def month_production(
    actor: SalesActor, department: SalesDepartment, month: date
) -> ProductionRead | None:
    """Выручка месяца для обзора отдела номеров; у отдела залов её нет."""
    config = await sales_config(actor)
    if not actor.can_view(department):
        raise not_found("Sales department")
    if not actor.can(SalesPermission.FINANCE, department):
        raise forbidden("Sales access does not allow finance")
    pms = opera_port(config)
    if pms is None or department is not SalesDepartment.ROOMS:
        return None
    production = await pms.fetch_production(current_tenant_id())
    if production is None:
        return None
    rules, first = config.sales, month.replace(day=1)
    rows = [row for row in production.rows if row.month == first]
    in_plan = {item.code.casefold(): item.label for item in rules.pms_segments if item.in_plan}
    return ProductionRead(
        report=report_state(PmsReport.PRODUCTION, production.taken_at, rules, pms),
        month=first,
        month_over=first < hotel_today(config).replace(day=1),
        covered=first in production.months,
        room_nights=sum(row.room_nights for row in rows),
        revenue=sum((row.revenue for row in rows), _ZERO),
        segments=_lines(rows, lambda row: row.segment, _labels(rules.pms_segments)),
        sources=_lines(rows, lambda row: row.source, _labels(rules.pms_sources)),
        companies=_lines(rows, lambda row: row.company, {}),
        plan_segments=list(dict.fromkeys(in_plan.values())),
        plan_revenue=sum((row.revenue for row in rows if row.segment.casefold() in in_plan), _ZERO)
        if in_plan
        else None,
    )


def _labels(items: Iterable[SalesPmsLabel]) -> dict[str, str]:
    return {item.code.casefold(): item.label for item in items}


def _lines(
    rows: Iterable[PmsProductionRow],
    key_of: Callable[[PmsProductionRow], str | None],
    labels: Mapping[str, str],
) -> list[ProductionLine]:
    """Ночи и выручка по подписи из настройки отеля (нет подписи — по самому коду), от большей
    выручки к меньшей. Коды с одной подписью и в разном регистре — одна строка."""
    names: dict[str | None, str | None] = {}
    nights: dict[str | None, int] = {}
    revenue: dict[str | None, Decimal] = {}
    for row in rows:
        code = key_of(row)
        name = labels.get(code.casefold(), code) if code is not None else None
        key = name.casefold() if name is not None else None
        names.setdefault(key, name)
        nights[key] = nights.get(key, 0) + row.room_nights
        revenue[key] = revenue.get(key, _ZERO) + row.revenue
    return [
        ProductionLine(label=names[key], room_nights=nights[key], revenue=revenue[key])
        for key in sorted(nights, key=lambda key: (-revenue[key], key or ""))
    ]
