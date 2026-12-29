"""«Скачать Excel» (spec 0093 §8): бюджеты отеля за год книгой (`book.py`).

Числа «Сводки» текущего года — те же, что на экране (охват `budget_scope`), прошлого — за весь
год; выключенное подразделение в книге есть, если у него были лимит или закупки. Закупки — года
по периоду, без черновиков; «К оплате» — на день выгрузки, за любой год; оплаты из учёта — года
по дате платежа, все, и ждущие сверки. Скачивают контролёр и наблюдатель, распорядитель — нет
(§6). Файл не хранится.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import extract, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import load_viewer, not_found
from hospitality.modules.budgets.allocations import read_allocation
from hospitality.modules.budgets.book import YearBook, render_book
from hospitality.modules.budgets.expenses import read_expense
from hospitality.modules.budgets.labels import period_label
from hospitality.modules.budgets.models import (
    BudgetAllocation,
    BudgetArticle,
    Department,
    ExpenseFact,
    Purchase,
)
from hospitality.modules.budgets.numbers import by_spent, compute_numbers, paid_by_purchase
from hospitality.modules.budgets.periods import BudgetScope, budget_scope, hotel_config, hotel_today
from hospitality.modules.budgets.purchases import read_purchase
from hospitality.modules.budgets.to_pay import load_to_pay
from hospitality.platform.config import TenantConfig, load_tenant_name
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.xlsx import XLSX_CONTENT_TYPE

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def _years(session: AsyncSession, current: int) -> list[int]:
    found = {current}
    for column in (BudgetAllocation.period_start, Purchase.period_start, ExpenseFact.paid_on):
        years = await session.scalars(
            select(extract("year", column)).where(column.is_not(None)).distinct()
        )
        found.update(int(year) for year in years)
    # Лимит на январь ставят в декабре: год, который не начался, — не выгрузка.
    return sorted((year for year in found if year <= current), reverse=True)


async def export_years(staff: StaffContext) -> list[int]:
    """Годы, за которые есть что скачать: текущий — всегда, новые сверху."""
    config = await hotel_config(staff.tenant_id)
    async with session_scope() as session:
        (await load_viewer(session, staff)).require_all()
        return await _years(session, hotel_today(config).year)


async def export_year(staff: StaffContext, year: int | None = None) -> ExportFile:
    """Книга года (без `year` — текущего). Нет данных за год или нет права — ERR-BUDGET-001."""
    config = await hotel_config(staff.tenant_id)
    today = hotel_today(config)
    chosen = today.year if year is None else year
    async with platform_session_scope() as session:
        hotel = await load_tenant_name(session, staff.tenant_id)
    people = {
        member.user_id: member.display_name for member in await list_tenant_members(staff.tenant_id)
    }
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        viewer.require_all()
        if chosen not in await _years(session, today.year):
            raise not_found()
        scope, scope_text = _scope(chosen, today, config)
        days = date(chosen, 1, 1), date(chosen, 12, 31)
        departments = {item.id: item for item in await session.scalars(select(Department))}
        numbers = await compute_numbers(session, departments, scope)
        purchases = (
            await session.scalars(
                select(Purchase)
                .where(Purchase.sent_at.is_not(None), Purchase.period_start.between(*days))
                .order_by(Purchase.sent_at, Purchase.created_at, Purchase.id)
            )
        ).all()
        journal = await session.scalars(
            select(BudgetAllocation)
            .where(BudgetAllocation.period_start.between(*days))
            .order_by(BudgetAllocation.created_at, BudgetAllocation.amount)
        )
        expenses = (
            await session.scalars(
                select(ExpenseFact)
                .where(ExpenseFact.paid_on.between(*days))
                .order_by(ExpenseFact.paid_on, ExpenseFact.created_at, ExpenseFact.id)
            )
        ).all()
        paid_for = {row.purchase_id for row in expenses if row.purchase_id is not None}
        memo_numbers: dict[uuid.UUID, str | None] = {
            purchase_id: number
            for purchase_id, number in await session.execute(
                select(Purchase.id, Purchase.memo_number).where(Purchase.id.in_(paid_for))
            )
        }
        book = YearBook(
            hotel=hotel,
            year=chosen,
            today=today,
            scope=scope_text,
            period=config.budgets.period,
            tz=config.tzinfo,
            numbers=[
                row
                for row in by_spent(numbers.values())
                if departments[row.department_id].is_active
                or row.limit_set
                or row.committed + row.paid > 0
            ],
            purchases=[read_purchase(row) for row in purchases],
            journal=[read_allocation(row) for row in journal],
            to_pay=await load_to_pay(session, viewer),
            expenses=[read_expense(row) for row in expenses],
            paid=await paid_by_purchase(session, [row.id for row in purchases]),
            memo_numbers=memo_numbers,
            departments={item.id: item.name for item in departments.values()},
            articles={item.id: item.name for item in await session.scalars(select(BudgetArticle))},
            people=people,
        )
    logger.info(
        "budgets.exported",
        year=chosen,
        purchases=len(book.purchases),
        to_pay=len(book.to_pay),
        expenses=len(book.expenses),
        user_id=str(staff.user_id),
    )
    return ExportFile(
        filename=book.filename, content_type=XLSX_CONTENT_TYPE, content=render_book(book)
    )


def _scope(year: int, today: date, config: TenantConfig) -> tuple[BudgetScope, str]:
    """Охват чисел «Сводки» и он же словами."""
    if year != today.year:
        last_day = date(year, 12, 31)
        return BudgetScope(first=date(year, 1, 1), current=last_day, last_day=last_day), (
            f"за {year} год"
        )
    scope = budget_scope(today, config.budgets)
    if config.budgets.carry_over:
        return scope, "с начала года"
    return scope, period_label(scope.current, config.budgets.period)
