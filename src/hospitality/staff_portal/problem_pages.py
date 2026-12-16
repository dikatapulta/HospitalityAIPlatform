"""Страницы «Сообщить о проблеме» (spec 0097): форма для любого уровня и список суперадмина.

Общие страницы кабинета — набором разделов не скрываются (`sections._COMMON_PAGES`). Форма —
обычная HTML-форма без JS (канон CSRF — как у заселения: `browser.is_cross_origin` + SameSite),
успех — 303 на `?sent=1`, чтобы обновление страницы не отправило сообщение второй раз.
Без `ENABLE_STAFF_PROBLEM_REPORT` форма — 404 (`problem.enabled`), список суперадмина — есть.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.staff_portal import browser, pages, problem
from hospitality.staff_portal.checkin import hotel_zone

router = APIRouter(tags=["staff-portal"])


@router.get(
    "/{tenant_slug}/problem",
    response_class=HTMLResponse,
    summary="Сообщить о проблеме: форма (spec 0097)",
)
async def problem_page(request: Request, tenant_slug: str, sent: bool = False) -> Response:
    """Поле «Что случилось?»; `?from=` — шаблон страницы, с которой пришли (из подвала)."""
    del tenant_slug
    if not problem.enabled():
        raise HTTPException(status_code=404)
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    context = problem.form_context(result, page=request.query_params.get("from"), sent=sent)
    return await pages.hotel_page(result, "problem.html", tenant_name=result.tenant_name, **context)


@router.post(
    "/{tenant_slug}/problem",
    response_class=HTMLResponse,
    summary="Сообщить о проблеме: отправить (spec 0097)",
)
async def problem_submit(
    request: Request,
    tenant_slug: str,
    text: Annotated[str, Form()] = "",
    page: Annotated[str, Form()] = "",
) -> Response:
    """Записать сообщение без имени автора. Дефолты полей — как у заселения: урезанный POST
    получает форму с ошибкой, а не 422-конверт."""
    if not problem.enabled():
        raise HTTPException(status_code=404)
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    refusal = await problem.submit(result, text=text, page=page)
    if refusal is None:
        return RedirectResponse(f"{problem.form_href(result.tenant_slug)}?sent=1", status_code=303)
    context = problem.form_context(result, page=page, text=text, error=refusal.text)
    return await pages.hotel_page(
        result,
        "problem.html",
        status_code=refusal.status_code,
        tenant_name=result.tenant_name,
        **context,
    )


@router.get(
    "/{tenant_slug}/problem/reports",
    response_class=HTMLResponse,
    summary="Сообщения о проблемах — суперадмину (spec 0097)",
)
async def problem_reports_page(request: Request, tenant_slug: str) -> Response:
    """Только суперадмин; остальным 404 — страница не выдаёт, что она есть."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    if not result.is_platform_admin:
        raise HTTPException(status_code=404)
    context = await problem.reports_context(await hotel_zone(result))
    return await pages.hotel_page(
        result, "problem_reports.html", tenant_name=result.tenant_name, **context
    )
