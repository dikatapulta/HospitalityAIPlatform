"""Страницы банкета (spec 0117 §6, #1897, #1902): «Банкеты» — стандарты и вход в форму, «Новый
банкет», «Изменить мероприятие» с отменой и «График банкетов».

Канон авторизации и рендера — `pages.py`. Кому страница, решает модуль: вести банкеты, предлагать и
утверждать стандарты и смотреть график вправе названные в настройке, менять мероприятие — его
автор; остальным — 404, как неизвестный адрес. Подключается раньше `memos_pages.py`: иначе
`…/memos/banquets` и `…/memos/calendar` попали бы во вкладку `{tab}`.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.staff_portal import (
    memos,
    memos_banquet_event,
    memos_banquets,
    memos_calendar,
    pages,
)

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


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}/banquet",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def banquet_event(request: Request, tenant_slug: str, memo_id: uuid.UUID) -> Response:
    """«Изменить мероприятие» и «Отменить мероприятие» — автору, с любой записки нынешней версии.
    Мероприятие уже изменили или вошедший не автор — на карточку записки: там сказано, что с ним;
    чужая — ERR-MEMO-001 (404)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    event = await memos_banquet_event.page_context(result, config, memo_id)
    if event is None:
        return RedirectResponse(memos.card_href(result, memo_id), status_code=303)
    context = {**await memos.tabs_context(result, None), **event}
    return await pages.hotel_page(result, "memo_banquet_event.html", **context)


@router.get("/{tenant_slug}/memos/calendar", response_class=HTMLResponse, include_in_schema=False)
async def banquets_calendar(
    request: Request, tenant_slug: str, month: str | None = None
) -> Response:
    """«График банкетов» (`memos_api.sees_calendar`) — остальным ERR-MEMO-001 (404)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    context = await memos_calendar.page_context(result, config, month)
    return await pages.hotel_page(result, "memo_calendar.html", **context)
