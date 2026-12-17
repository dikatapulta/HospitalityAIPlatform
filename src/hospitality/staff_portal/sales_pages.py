"""Страницы раздела «Продажи» (spec 0098 §4, §7; #1513): «Запросы» с отборами, «Клиенты»,
карточка запроса и карточка клиента.

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, затем отметка доступа
(`sales.require_view`, 404 без неё или при выключенном разделе). Действия — `sales_api.py`,
после действия JS перезагружает страницу. Отбор — `?show=`, канал — `?source=`, вид — `?kind=`;
незнакомое значение отбора не ломает страницу, а показывает все. `?client=<id>` открывает
«Добавить запрос» с этим клиентом (кнопка «Новый запрос» карточки клиента).
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.sales import api as sales_api
from hospitality.staff_portal import pages, sales, sales_card, sales_views

router = APIRouter(tags=["staff-portal"])

_SHOWS: Final = frozenset(key for key, _ in sales_views.FILTERS)
_CLIENT_KINDS: Final = frozenset(kind.value for kind in sales_api.ClientKind)


def _enum[E: (sales_api.InquirySource, sales_api.InquiryKind)](
    enum_class: type[E], value: str | None
) -> E | None:
    try:
        return enum_class(value) if value else None
    except ValueError:
        return None


def _uuid(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


@router.get(
    "/{tenant_slug}/sales",
    response_class=HTMLResponse,
    summary="«Продажи»: запросы клиентов с отборами (spec 0098 §4)",
)
async def sales_page(
    request: Request,
    tenant_slug: str,
    show: str | None = None,
    source: str | None = None,
    kind: str | None = None,
    client: str | None = None,
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    query = sales_views.InquiryQuery(
        show=show if show in _SHOWS else sales_views.SHOW_ALL,
        source=_enum(sales_api.InquirySource, source),
        kind=_enum(sales_api.InquiryKind, kind),
    )
    context = sales_views.page_context(result, actor, config, sales_views.TAB_INQUIRIES)
    context.update(
        await sales_views.inquiries_context(result, actor, config, query, new_client=_uuid(client))
    )
    return await pages.hotel_page(result, "sales.html", **context)


@router.get(
    "/{tenant_slug}/sales/clients",
    response_class=HTMLResponse,
    summary="«Продажи»: клиенты — компании, агентства, частные (spec 0098 §3)",
)
async def sales_clients_page(
    request: Request, tenant_slug: str, q: str = "", kind: str = ""
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    context = sales_views.page_context(result, actor, config, sales_views.TAB_CLIENTS)
    context.update(
        await sales_views.clients_context(
            result,
            actor,
            config,
            search=q.strip()[: sales_views.MAX_SEARCH],
            kind=kind if kind in _CLIENT_KINDS else "",
        )
    )
    return await pages.hotel_page(result, "sales.html", **context)


@router.get(
    "/{tenant_slug}/sales/inquiries/{inquiry_id}",
    response_class=HTMLResponse,
    summary="«Продажи»: карточка запроса — расчёт, шаги, следующий шаг (spec 0098 §4–§5)",
)
async def sales_inquiry_page(request: Request, tenant_slug: str, inquiry_id: uuid.UUID) -> Response:
    """Запрос своего отдела; чужой, несуществующий или связанный другого отдела — 404."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    context = sales_views.page_context(result, actor, config, sales_views.TAB_INQUIRIES)
    context.update(await sales_card.inquiry_context(result, actor, config, inquiry_id))
    return await pages.hotel_page(result, "sales_inquiry.html", **context)


@router.get(
    "/{tenant_slug}/sales/clients/{client_id}",
    response_class=HTMLResponse,
    summary="«Продажи»: карточка клиента — условия, контакты, история (spec 0098 §3)",
)
async def sales_client_page(request: Request, tenant_slug: str, client_id: uuid.UUID) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    context = sales_views.page_context(result, actor, config, sales_views.TAB_CLIENTS)
    context.update(await sales_card.client_context(result, actor, config, client_id))
    return await pages.hotel_page(result, "sales_client.html", **context)
