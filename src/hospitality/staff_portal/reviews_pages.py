"""Страницы раздела «Ответы на отзывы» (spec 0111 §4; #1658): черновик и «Настройки».

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, затем права раздела
(`reviews.require_section`, `reviews.require_settings`; 404 без них). Действия — `reviews_api.py`.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.staff_portal import pages, reviews

router = APIRouter(prefix="/{tenant_slug}/reviews", tags=["staff-portal"])


@router.get(
    "",
    response_class=HTMLResponse,
    summary="«Ответы на отзывы»: черновик ответа на отзыв с площадки (spec 0111 §4)",
)
async def reviews_page(request: Request, tenant_slug: str) -> Response:
    """Нет отметки согласия на ИИ — 403 «Раздел закрыт» (spec 0082 §2.3)."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await reviews.require_section(result)
    context = reviews.draft_context(result)
    status_code = 403 if context["closed"] else 200
    return await pages.hotel_page(result, "reviews.html", status_code=status_code, **context)


@router.get(
    "/settings",
    response_class=HTMLResponse,
    summary="«Ответы на отзывы»: подпись, запреты, контакт и образцы — менеджер (spec 0111 §4)",
)
async def review_settings_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await reviews.require_settings(result)
    return await pages.hotel_page(
        result, "review_settings.html", **reviews.settings_context(result, config)
    )
