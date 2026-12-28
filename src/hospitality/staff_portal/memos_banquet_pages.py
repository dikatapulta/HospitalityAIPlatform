"""Страницы банкета (spec 0117 §6, #1897): «Банкеты» — стандарты и вход в форму, «Новый банкет».

Канон авторизации и рендера — `pages.py`. Кому страница, решает модуль: вести банкеты, предлагать и
утверждать стандарты вправе названные в настройке, остальным — 404, как неизвестный адрес.
Подключается раньше `memos_pages.py`: иначе `…/memos/banquets` попал бы во вкладку `{tab}`.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.staff_portal import memos, memos_banquets, pages

router = APIRouter(tags=["staff-portal"])


@router.get("/{tenant_slug}/memos/banquets", response_class=HTMLResponse, include_in_schema=False)
async def banquets_page(request: Request, tenant_slug: str) -> Response:
    """Вкладка «Банкеты» (`memos.sees_banquets`)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    if not memos.sees_banquets(result, config):
        raise HTTPException(status_code=404)
    context = {
        **await memos.tabs_context(result, memos.BANQUETS_TAB),
        **await memos_banquets.standards_context(result, config),
    }
    return await pages.hotel_page(result, "memo_banquets.html", **context)


@router.get(
    "/{tenant_slug}/memos/banquets/new", response_class=HTMLResponse, include_in_schema=False
)
async def banquet_new(request: Request, tenant_slug: str) -> Response:
    """Форма «Новый банкет» — тому, кто ведёт банкеты; остальным — ERR-MEMO-001 (404)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    context = {
        **await memos.tabs_context(result, None),
        **await memos_banquets.new_context(result),
    }
    return await pages.hotel_page(result, "memo_banquet_new.html", **context)
