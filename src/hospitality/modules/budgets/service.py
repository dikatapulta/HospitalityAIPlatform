"""Справочники бюджетов (spec 0093 §3, §6): подразделения, их распорядители и статьи.

Ведёт только контролёр бюджета; видят — все, у кого есть раздел (статьи нужны форме
закупки). Не удаляется ничего: на подразделение и статью ссылаются журнал и закупки, поэтому
их выключают (`is_active`), а не стирают. Распорядителей у подразделения до пяти, и это
действующие сотрудники отеля. Названия в отеле не повторяются.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import BudgetViewer, load_viewer, not_found
from hospitality.modules.budgets.models import BudgetArticle, Department, DepartmentOwner
from hospitality.modules.budgets.schemas import (
    MAX_DEPARTMENT_OWNERS,
    ArticleRead,
    DepartmentRead,
    NameInput,
)
from hospitality.platform.staff_budget_access import active_member_ids
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

Directory = type[Department] | type[BudgetArticle]


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


async def _controller(session: AsyncSession, staff: StaffContext) -> BudgetViewer:
    viewer = await load_viewer(session, staff)
    viewer.require_controller()
    return viewer


async def _require_free_name(
    session: AsyncSession, model: Directory, name: str, *, own_id: uuid.UUID | None = None
) -> None:
    taken = await session.scalar(select(model.id).where(model.name == name))
    if taken is not None and taken != own_id:
        raise _invalid("Такое название уже есть.")


async def _owner_ids(session: AsyncSession, department_id: uuid.UUID) -> tuple[uuid.UUID, ...]:
    found = await session.scalars(
        select(DepartmentOwner.user_id)
        .where(DepartmentOwner.department_id == department_id)
        .order_by(DepartmentOwner.created_at, DepartmentOwner.user_id)
    )
    return tuple(found)


async def _department_read(session: AsyncSession, department: Department) -> DepartmentRead:
    return DepartmentRead(
        id=department.id,
        name=department.name,
        is_active=department.is_active,
        owner_ids=await _owner_ids(session, department.id),
    )


def _article_read(article: BudgetArticle) -> ArticleRead:
    return ArticleRead(id=article.id, name=article.name, is_active=article.is_active)


async def create_department(staff: StaffContext, data: NameInput) -> DepartmentRead:
    async with session_scope() as session:
        await _controller(session, staff)
        await _require_free_name(session, Department, data.name)
        department = Department(name=data.name)
        session.add(department)
        await session.flush()
        logger.info("budgets.department_created", department_id=str(department.id))
        return await _department_read(session, department)


async def update_department(
    staff: StaffContext, department_id: uuid.UUID, data: NameInput, *, is_active: bool
) -> DepartmentRead:
    """Переименовать или выключить: выключенному не задают лимит и не пишут закупку."""
    async with session_scope() as session:
        await _controller(session, staff)
        department = await session.get(Department, department_id)
        if department is None:
            raise not_found()
        await _require_free_name(session, Department, data.name, own_id=department.id)
        department.name = data.name
        department.is_active = is_active
        logger.info(
            "budgets.department_updated", department_id=str(department_id), is_active=is_active
        )
        return await _department_read(session, department)


async def set_department_owners(
    staff: StaffContext, department_id: uuid.UUID, owner_ids: Collection[uuid.UUID]
) -> DepartmentRead:
    """Заменить список распорядителей целиком (§6): до пяти действующих сотрудников отеля."""
    wanted = set(owner_ids)
    async with session_scope() as session:
        await _controller(session, staff)
        department = await session.get(Department, department_id)
        if department is None:
            raise not_found()
        if len(wanted) > MAX_DEPARTMENT_OWNERS:
            raise _invalid(f"Распорядителей у подразделения — не больше {MAX_DEPARTMENT_OWNERS}.")
        if await active_member_ids(staff.tenant_id, wanted) != wanted:
            raise _invalid("Распорядителем назначают действующего сотрудника отеля.")
        current = set(await _owner_ids(session, department_id))
        if current - wanted:
            await session.execute(
                delete(DepartmentOwner).where(
                    DepartmentOwner.department_id == department_id,
                    DepartmentOwner.user_id.in_(current - wanted),
                )
            )
        for user_id in sorted(wanted - current):
            session.add(DepartmentOwner(department_id=department_id, user_id=user_id))
        await session.flush()
        logger.info("budgets.owners_set", department_id=str(department_id), owners=len(wanted))
        return await _department_read(session, department)


async def list_departments(staff: StaffContext) -> list[DepartmentRead]:
    """Подразделения, которые сотрудник видит: контролёр и наблюдатель — все, распорядитель —
    свои; по названию, действующие выше."""
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        departments = (
            await session.scalars(
                select(Department).order_by(Department.is_active.desc(), Department.name)
            )
        ).all()
        return [
            await _department_read(session, department)
            for department in departments
            if viewer.can_view(department.id)
        ]


async def budget_viewer(staff: StaffContext) -> BudgetViewer:
    """Права сотрудника — экрану кабинета, чтобы решить, что показать (вкладки, кнопки).
    Каждое действие проверяет их само заново: экран решает только вид."""
    async with session_scope() as session:
        return await load_viewer(session, staff)


async def has_budget_access(staff: StaffContext) -> bool:
    """Есть ли у сотрудника раздел «Бюджеты» (§6): отметка или распорядительство."""
    return (await budget_viewer(staff)).has_access


async def create_article(staff: StaffContext, data: NameInput) -> ArticleRead:
    async with session_scope() as session:
        await _controller(session, staff)
        await _require_free_name(session, BudgetArticle, data.name)
        article = BudgetArticle(name=data.name)
        session.add(article)
        await session.flush()
        logger.info("budgets.article_created", article_id=str(article.id))
        return _article_read(article)


async def update_article(
    staff: StaffContext, article_id: uuid.UUID, data: NameInput, *, is_active: bool
) -> ArticleRead:
    """Переименовать или выключить: выключенную статью новой закупке не выбрать."""
    async with session_scope() as session:
        await _controller(session, staff)
        article = await session.get(BudgetArticle, article_id)
        if article is None:
            raise not_found()
        await _require_free_name(session, BudgetArticle, data.name, own_id=article.id)
        article.name = data.name
        article.is_active = is_active
        logger.info("budgets.article_updated", article_id=str(article_id), is_active=is_active)
        return _article_read(article)


async def list_articles(staff: StaffContext) -> list[ArticleRead]:
    """Статьи отеля — всем, у кого есть раздел; без раздела — ERR-BUDGET-001."""
    async with session_scope() as session:
        if not (await load_viewer(session, staff)).has_access:
            raise not_found()
        articles = await session.scalars(
            select(BudgetArticle).order_by(BudgetArticle.is_active.desc(), BudgetArticle.name)
        )
        return [_article_read(article) for article in articles]
