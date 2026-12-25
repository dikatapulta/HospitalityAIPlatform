"""Страницы раздела «Бюджеты» (spec 0093 §8): «Сводка», «Закупки», экран подразделения, форма
закупки, «Настройки».

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, затем раздел
(`budgets.require_view`: флаг отеля и отметка или подразделение, иначе 404). Чужое
подразделение модуль отвечает ERR-BUDGET-001 — здесь это 404 страницы, как неизвестный
адрес. Действия — `budgets_api.py`, после действия JS перезагружает страницу.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.budgets import api as budgets_api
from hospitality.shared.errors import AppError
from hospitality.staff_portal import (
    budgets,
    budgets_purchase_form,
    budgets_settings,
    budgets_views,
    pages,
)

router = APIRouter(tags=["staff-portal"])

_TEMPLATE = "budgets.html"
_FORM_TEMPLATE = "budget_purchase.html"


async def _or_404(call: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    try:
        return await call
    except AppError as error:
        if error.code == budgets_api.ERR_BUDGET_NOT_FOUND:
            raise HTTPException(status_code=404) from None
        raise


@router.get(
    "/{tenant_slug}/budgets",
    response_class=HTMLResponse,
    summary="Бюджеты: сводка подразделений или экран своего подразделения (spec 0093 §8)",
)
async def budgets_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await budgets.require_view(result)
    context = await _or_404(budgets_views.summary_context(result, config))
    return await pages.hotel_page(result, _TEMPLATE, **context)


@router.get(
    "/{tenant_slug}/budgets/departments/{department_id}",
    response_class=HTMLResponse,
    summary="Бюджеты: числа, закупки и журнал лимитов подразделения (spec 0093 §8)",
)
async def budget_department_page(
    request: Request, tenant_slug: str, department_id: uuid.UUID
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await budgets.require_view(result)
    context = await _or_404(budgets_views.department_context(result, config, department_id))
    return await pages.hotel_page(result, _TEMPLATE, **context)


@router.get(
    "/{tenant_slug}/budgets/settings",
    response_class=HTMLResponse,
    summary="Бюджеты: подразделения, распорядители и статьи — контролёру (spec 0093 §6)",
)
async def budget_settings_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await budgets.require_view(result)
    context = await _or_404(budgets_settings.settings_context(result, config))
    return await pages.hotel_page(result, _TEMPLATE, **context)


@router.get(
    "/{tenant_slug}/budgets/purchases",
    response_class=HTMLResponse,
    summary="Бюджеты: закупки всех видимых подразделений (spec 0093 §8)",
)
async def budget_purchases_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await budgets.require_view(result)
    context = await _or_404(budgets_views.purchases_context(result))
    return await pages.hotel_page(result, _TEMPLATE, **context)


@router.get(
    "/{tenant_slug}/budgets/purchases/new",
    response_class=HTMLResponse,
    summary="Бюджеты: «Новая закупка» — распорядителю (spec 0093 §4)",
)
async def budget_purchase_new(
    request: Request, tenant_slug: str, department: uuid.UUID | None = None
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await budgets.require_view(result)
    context = await _or_404(
        budgets_purchase_form.form_context(result, config, department_id=department)
    )
    return await pages.hotel_page(result, _FORM_TEMPLATE, **context)


@router.get(
    "/{tenant_slug}/budgets/purchases/{memo_id:uuid}/edit",
    response_class=HTMLResponse,
    summary="Бюджеты: свой черновик закупки (spec 0093 §4)",
)
async def budget_purchase_edit(request: Request, tenant_slug: str, memo_id: uuid.UUID) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await budgets.require_view(result)
    context = await _or_404(budgets_purchase_form.form_context(result, config, memo_id=memo_id))
    return await pages.hotel_page(result, _FORM_TEMPLATE, **context)
