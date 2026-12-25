"""Экраны раздела «Бюджеты» (spec 0093 §8): «Сводка» и экран подразделения.

Числа, списки и права — из `budgets_api`; здесь только подписи и раскладка. Кому какая
вкладка и кнопка — по `BudgetViewer`: это вид, а не защита, каждое действие модуль проверяет
сам. Контролёр видит «Сводку» с «Задать лимит» и «Перенести», «Закупки» всех подразделений,
«К оплате» и «Настройки» (`budgets_settings.py`), наблюдатель — первые три без кнопок;
«Скачать Excel» — обоим. Распорядитель без отметки — свои подразделения. «Новая закупка» —
распорядителю (`budgets_purchase_form.py`), «Закупка завершена» — ему и контролёру. «Сверка» —
PR 5 серии (spec 0093 §10). Слова, общие с книгой Excel, — у модуля (`budgets_api.STATE_LABELS`).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.api import period_label
from hospitality.platform.budget_config import BudgetPeriod
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import utc_now
from hospitality.staff_portal import budgets

TAB_SUMMARY: Final = "summary"
TAB_PURCHASES: Final = "purchases"
TAB_TO_PAY: Final = "to_pay"
TAB_SETTINGS: Final = "settings"
TAB_DEPARTMENT: Final = "department"

_STEP_MONTHS: Final = {BudgetPeriod.MONTH: 1, BudgetPeriod.QUARTER: 3, BudgetPeriod.YEAR: 12}

OVER_LIMIT: Final = "сверх лимита"
COMPLETE: Final = "Закупка завершена"
COMPLETE_CONFIRM: Final = (
    "Завершить закупку на {amount}? Завершайте, когда она куплена и оплачена: сумма останется в "
    "расходе — «Оплачено», а из списка «К оплате» закупка уйдёт. Отменить нельзя. Закупка не "
    "состоялась — скажите контролёру бюджета: он вернёт сумму строкой лимита."
)
TO_PAY_HINT: Final = (
    "Одобренные закупки, ещё не оплаченные полностью. Номер записки впишите в назначение "
    "платежа — по нему оплата найдёт закупку."
)
TO_PAY_EMPTY: Final = "Неоплаченных одобренных закупок нет."
LIMIT_HINT: Final = (
    "Лимит не исправляется задним числом: ошибку исправляет новая строка. История — в журнале "
    "лимитов."
)
NEAR_END: Final = "Бюджет подходит к концу: израсходовано {n} %."
EXHAUSTED: Final = (
    "Лимит исчерпан. Новая закупка пойдёт как превышение — её увидит контролёр бюджета."
)
NO_LIMIT: Final = "Лимит на {period} ещё не задан."
LIMIT_SINCE_YEAR: Final = "Лимит с начала года"
LIMIT_FOR_PERIOD: Final = "Лимит на {period}"
COMMITTED: Final = "На подписи и одобрено"
PAID: Final = "Оплачено"
FREE: Final = "Свободно"
SPENT: Final = "Израсходовано {n} %"


def money(value: Decimal) -> str:
    """«1 250 000 ₸», копейки — только когда они есть (как в «Продажах»)."""
    whole = value == value.to_integral_value()
    text = f"{value:,.0f}" if whole else f"{value:,.2f}"
    return text.replace(",", "\u202f").replace(".", ",").replace("-", "−") + "\u00a0₸"


def hotel_today(config: TenantConfig) -> date:
    return utc_now().astimezone(config.tzinfo).date()


def period_choices(today: date, period: BudgetPeriod) -> list[dict[str, Any]]:
    """Периоды форм лимита и переноса: этот год и следующий (лимит на январь ставят в
    декабре); выбран текущий."""
    current = budgets_api.period_start(today, period)
    return [
        {
            "value": start.isoformat(),
            "label": period_label(start, period),
            "selected": start == current,
        }
        for year in (today.year, today.year + 1)
        for start in (date(year, month, 1) for month in range(1, 13, _STEP_MONTHS[period]))
    ]


def tabs(staff: StaffContext, viewer: budgets_api.BudgetViewer, tab: str) -> list[dict[str, Any]]:
    """Вкладки — у контролёра и наблюдателя; распорядителю без отметки вкладок не нужно."""
    if not viewer.sees_all:
        return []
    base = f"/staff/{staff.tenant_slug}/budgets"
    items = [
        (TAB_SUMMARY, "Сводка", base),
        (TAB_PURCHASES, "Закупки", base + "/purchases"),
        (TAB_TO_PAY, "К оплате", base + "/to-pay"),
    ]
    if viewer.is_controller:
        items.append((TAB_SETTINGS, "Настройки", base + "/settings"))
    return [
        {"key": key, "title": title, "href": href, "current": key == tab}
        for key, title, href in items
    ]


async def base_context(
    staff: StaffContext, tab: str
) -> tuple[dict[str, Any], budgets_api.BudgetViewer]:
    viewer = await budgets_api.budget_viewer(staff)
    return {
        "page_title": budgets.NAV_TITLE,
        "page_sub": budgets.PAGE_SUB,
        "tab": tab,
        "tabs": tabs(staff, viewer, tab),
        "can_edit": viewer.is_controller,
        "actions_endpoint": f"/staff/{staff.tenant_slug}/api/budgets",
        "base_href": f"/staff/{staff.tenant_slug}/budgets",
        "new_purchase_href": None,
        "exports": [],
        "complete_label": COMPLETE,
    }, viewer


def new_purchase_href(
    staff: StaffContext, department: budgets_api.DepartmentRead | None
) -> str | None:
    """«Новая закупка» — распорядителю действующего подразделения (§6); остальным кнопки нет."""
    if department is None or not department.is_active or staff.user_id not in department.owner_ids:
        return None
    return f"/staff/{staff.tenant_slug}/budgets/purchases/new?department={department.id}"


def _summary_row(numbers: budgets_api.BudgetNumbers, name: str, href: str) -> dict[str, Any]:
    return {
        "name": name,
        "href": href,
        "limit": money(numbers.limit),
        "committed": money(numbers.committed),
        "paid": money(numbers.paid),
        "free": money(numbers.free),
        "over": numbers.free < 0,
        "percent": "—" if numbers.spent_percent is None else f"{numbers.spent_percent} %",
    }


async def summary_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """«Сводка» (§8): подразделения по убыванию процента; контролёру — формы лимита и
    переноса. Распорядитель без отметки с одним подразделением сразу видит его экран."""
    context, viewer = await base_context(staff, TAB_SUMMARY)
    departments = await budgets_api.list_departments(staff)
    active = [department for department in departments if department.is_active]
    if not viewer.sees_all and len(active) == 1:
        return await department_context(staff, config, active[0].id)
    names = {department.id: department.name for department in departments}
    base = context["base_href"]
    years = await budgets_api.export_years(staff) if viewer.sees_all else []
    settings = config.budgets
    today = hotel_today(config)
    context.update(
        rows=[
            _summary_row(
                numbers, names[numbers.department_id], f"{base}/departments/{numbers.department_id}"
            )
            for numbers in await budgets_api.list_numbers(staff)
        ],
        period_title=period_label(
            budgets_api.period_start(today, settings.period), settings.period
        ),
        departments=[{"id": str(item.id), "name": item.name} for item in active],
        periods=period_choices(today, settings.period),
        limit_hint=LIMIT_HINT,
        exports=[{"year": year, "href": f"{base}/export?year={year}"} for year in years],
        new_purchase_href=next(
            (href for item in active if (href := new_purchase_href(staff, item)) is not None), None
        ),
    )
    return context


def notice(
    numbers: budgets_api.BudgetNumbers, thresholds: tuple[int, ...], period: str
) -> str | None:
    """Плашка экрана подразделения (§8): лимита нет, исчерпан или подходит к концу.

    Процента нет и у лимита, который задали, а потом сняли или перенесли до нуля
    (`limit_set`): он не «ещё не задан», а исчерпан."""
    percent = numbers.spent_percent
    if percent is None:
        return EXHAUSTED if numbers.limit_set else NO_LIMIT.format(period=period)
    if percent >= 100:
        return EXHAUSTED
    if any(threshold <= percent for threshold in thresholds if threshold < 100):
        return NEAR_END.format(n=percent)
    return None


def _tiles(
    numbers: budgets_api.BudgetNumbers, *, carry_over: bool, period: str
) -> list[dict[str, str]]:
    limit_title = LIMIT_SINCE_YEAR if carry_over else LIMIT_FOR_PERIOD.format(period=period)
    return [
        {"label": limit_title, "value": money(numbers.limit)},
        {"label": COMMITTED, "value": money(numbers.committed)},
        {"label": PAID, "value": money(numbers.paid)},
        {"label": FREE, "value": money(numbers.free)},
    ]


def _spending(
    purchases: list[budgets_api.PurchaseRead],
    numbers: budgets_api.BudgetNumbers,
    articles: dict[uuid.UUID, str],
) -> list[dict[str, str]]:
    """«Куда ушли деньги» (§8): занятое и оплаченное в охвате чисел по статьям, крупные
    сверху; в сумме — «Занято» и «Оплачено» плиток."""
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for purchase in purchases:
        if (
            purchase.state in budgets_api.SPENT_STATES
            and purchase.period_start is not None
            and numbers.scope_start <= purchase.period_start <= numbers.period_start
        ):
            totals[budgets_api.article_label(purchase.article_id, articles)] += purchase.amount
    return [
        {"article": name, "amount": money(total)}
        for name, total in sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    ]


def _purchase_row(
    staff: StaffContext,
    viewer: budgets_api.BudgetViewer,
    purchase: budgets_api.PurchaseRead,
    articles: dict[uuid.UUID, str],
    departments: dict[uuid.UUID, str],
) -> dict[str, Any]:
    """Строка закупки (§6): записку открывает ссылкой только её автор — остальные видят строку,
    а текст записки — лишь её участники."""
    own_memo = purchase.memo_id is not None and purchase.author_id == staff.user_id
    completable = purchase.state is budgets_api.PurchaseState.APPROVED and viewer.can_complete(
        purchase.department_id
    )
    return {
        "number": purchase.memo_number or "",
        "href": f"/staff/{staff.tenant_slug}/memos/{purchase.memo_id}" if own_memo else None,
        "department": departments.get(purchase.department_id, ""),
        "over": OVER_LIMIT if purchase.over_limit_by is not None else None,
        "complete_path": f"/purchases/{purchase.id}/complete" if completable else None,
        "complete_confirm": COMPLETE_CONFIRM.format(amount=money(purchase.amount)),
        "description": purchase.description,
        "article": budgets_api.article_label(purchase.article_id, articles),
        "amount": money(purchase.amount),
        "state": budgets_api.STATE_LABELS[purchase.state],
    }


def _journal(
    rows: list[budgets_api.AllocationRead],
    department_id: uuid.UUID,
    departments: dict[uuid.UUID, str],
    people: dict[uuid.UUID, str],
    config: TenantConfig,
) -> list[dict[str, str]]:
    """Журнал лимитов подразделения (§3), новые сверху; у переноса — откуда или куда."""
    what = budgets_api.allocation_labels(rows, departments)
    return [
        {
            "when": row.created_at.astimezone(config.tzinfo).strftime("%d.%m.%Y %H:%M"),
            "period": period_label(row.period_start, config.budgets.period),
            "what": what[row.id],
            "amount": money(row.amount),
            "reason": row.reason,
            "who": people.get(row.created_by_id, "—"),
        }
        for row in rows
        if row.department_id == department_id
    ]


async def department_context(
    staff: StaffContext, config: TenantConfig, department_id: uuid.UUID
) -> dict[str, Any]:
    """Экран подразделения (§8, «Распорядитель»): числа, полоса, плашка порога, закупки,
    «Куда ушли деньги» и журнал лимитов. Не видит подразделения — ERR-BUDGET-001 (404)."""
    numbers = await budgets_api.department_numbers(staff, department_id)
    context, viewer = await base_context(staff, TAB_DEPARTMENT)
    visible = {item.id: item for item in await budgets_api.list_departments(staff)}
    departments = {item.id: item.name for item in visible.values()}
    articles = {item.id: item.name for item in await budgets_api.list_articles(staff)}
    purchases = await budgets_api.list_purchases(staff, department_id=department_id)
    people = {
        member.user_id: member.display_name for member in await list_tenant_members(staff.tenant_id)
    }
    allocations = await budgets_api.list_allocations(staff)
    settings = config.budgets
    period = period_label(numbers.period_start, settings.period)
    context.update(
        department_name=departments.get(department_id, ""),
        period_title=period,
        tiles=_tiles(numbers, carry_over=settings.carry_over, period=period),
        spent=None
        if numbers.spent_percent is None
        else {
            "percent": min(numbers.spent_percent, 100),
            "label": SPENT.format(n=numbers.spent_percent),
        },
        over=numbers.free < 0,
        notice=notice(numbers, settings.alert_thresholds, period),
        purchases=[
            _purchase_row(staff, viewer, purchase, articles, departments) for purchase in purchases
        ],
        new_purchase_href=new_purchase_href(staff, visible.get(department_id)),
        spending=_spending(purchases, numbers, articles),
        journal=_journal(allocations, department_id, departments, people, config),
    )
    return context


async def purchases_context(staff: StaffContext) -> dict[str, Any]:
    """Вкладка «Закупки» (§8): закупки всех видимых подразделений, новые сверху."""
    context, viewer = await base_context(staff, TAB_PURCHASES)
    departments = {item.id: item.name for item in await budgets_api.list_departments(staff)}
    articles = {item.id: item.name for item in await budgets_api.list_articles(staff)}
    context.update(
        purchases=[
            _purchase_row(staff, viewer, purchase, articles, departments)
            for purchase in await budgets_api.list_purchases(staff)
        ]
    )
    return context


async def to_pay_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Вкладка «К оплате» (§7, §8) — бухгалтерии: контролёру и наблюдателю, распорядителю её
    нет (404). Кнопок нет: закупку закрывает «Закупка завершена» на «Закупках»."""
    context, viewer = await base_context(staff, TAB_TO_PAY)
    if not viewer.sees_all:
        raise HTTPException(status_code=404)
    departments = {item.id: item.name for item in await budgets_api.list_departments(staff)}
    articles = {item.id: item.name for item in await budgets_api.list_articles(staff)}
    context.update(
        to_pay_hint=TO_PAY_HINT,
        to_pay_empty=TO_PAY_EMPTY,
        to_pay=[
            {
                "number": row.memo_number or "—",
                "approved": row.approved_at.astimezone(config.tzinfo).strftime("%d.%m.%Y"),
                "department": departments.get(row.department_id, ""),
                "article": budgets_api.article_label(row.article_id, articles),
                "description": row.description,
                "amount": money(row.amount),
                "remaining": money(row.remaining),
            }
            for row in await budgets_api.list_to_pay(staff)
        ],
    )
    return context
