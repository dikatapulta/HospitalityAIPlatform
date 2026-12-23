"""Действия раздела «Бюджеты» (spec 0093 §4 п. 1, §6, §9): справочники, лимит, перенос и
отметка доступа в «Сотрудниках».

Каждое действие — CSRF-щит, любой уровень и флаг отеля (`budgets.section_action`); право на
само действие (только контролёр) проверяет модуль по базе: не контролёру — ERR-BUDGET-001
(404), как несуществующее. Схемы ввода — модуля (`NameInput`, `LimitInput`, `TransferInput`):
пределы длины и суммы одни на кабинет и модуль. Отметку доступа ставит только суперадмин.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform import staff_budget_access, staff_superadmin
from hospitality.platform.models import BudgetAccess
from hospitality.staff_portal import budgets, queue
from hospitality.staff_portal.browser import require_json_same_origin

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])


class DirectoryUpdateBody(budgets_api.NameInput):
    """«Изменить» подразделение или статью: название и «действует»."""

    is_active: bool


class OwnersBody(BaseModel):
    """Распорядители подразделения — список целиком (§6)."""

    model_config = ConfigDict(extra="forbid")

    owner_ids: list[uuid.UUID] = Field(max_length=budgets_api.MAX_DEPARTMENT_OWNERS)


class BudgetAccessBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access: BudgetAccess | None


@router.post("/budgets/departments", summary="Бюджеты: добавить подразделение")
async def create_budget_department(request: Request, body: budgets_api.NameInput) -> dict[str, str]:
    staff = await budgets.section_action(request)
    created = await budgets_api.create_department(staff, body)
    return {"id": str(created.id)}


@router.post("/budgets/departments/{department_id}", summary="Бюджеты: переименовать или выключить")
async def update_budget_department(
    request: Request, department_id: uuid.UUID, body: DirectoryUpdateBody
) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.update_department(staff, department_id, body, is_active=body.is_active)
    return {"ok": True}


@router.post(
    "/budgets/departments/{department_id}/owners",
    summary="Бюджеты: распорядители подразделения (spec 0093 §6)",
)
async def set_budget_department_owners(
    request: Request, department_id: uuid.UUID, body: OwnersBody
) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.set_department_owners(staff, department_id, body.owner_ids)
    return {"ok": True}


@router.post("/budgets/articles", summary="Бюджеты: добавить статью")
async def create_budget_article(request: Request, body: budgets_api.NameInput) -> dict[str, str]:
    staff = await budgets.section_action(request)
    created = await budgets_api.create_article(staff, body)
    return {"id": str(created.id)}


@router.post("/budgets/articles/{article_id}", summary="Бюджеты: переименовать или выключить")
async def update_budget_article(
    request: Request, article_id: uuid.UUID, body: DirectoryUpdateBody
) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.update_article(staff, article_id, body, is_active=body.is_active)
    return {"ok": True}


@router.post("/budgets/limits", summary="Бюджеты: «Задать лимит» — строка журнала (spec 0093 §4)")
async def add_budget_limit(request: Request, body: budgets_api.LimitInput) -> dict[str, str]:
    staff = await budgets.section_action(request)
    row = await budgets_api.add_limit(staff, body)
    return {"id": str(row.id)}


@router.post(
    "/budgets/transfers",
    summary="Бюджеты: «Перенести между подразделениями» — пара строк журнала (spec 0093 §9)",
)
async def add_budget_transfer(request: Request, body: budgets_api.TransferInput) -> dict[str, str]:
    staff = await budgets.section_action(request)
    given, _taken = await budgets_api.transfer(staff, body)
    return {"transfer_id": str(given.transfer_id)}


@router.post(
    "/team/members/{user_id}/budget-access",
    summary="Суперадмин: дать или снять доступ к бюджетам (spec 0093 §6)",
)
async def set_team_member_budget_access(
    request: Request, user_id: uuid.UUID, body: BudgetAccessBody
) -> dict[str, bool]:
    """Только суперадмин, по приказу отеля: «контролёр» или «наблюдатель», не себе и не
    суперадмину; контролёров — не больше трёх (ERR-AUTH-023). Раздел выключен — дать нельзя
    (404), снять можно."""
    require_json_same_origin(request)
    context = await staff_superadmin.require_superadmin(request)
    if body.access is not None and not budgets.section_on(await queue.tenant_config(context)):
        raise HTTPException(status_code=404)
    await staff_budget_access.set_budget_access(
        user_id, context.tenant_id, access=body.access, actor=context.actor()
    )
    return {"ok": True}
