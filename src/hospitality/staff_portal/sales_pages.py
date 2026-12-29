"""Страницы раздела «Продажи» (spec 0098 §4, §7; #1513, #1642): «Запросы» с отборами, «Клиенты»,
«Деньги» (`?dept=`, `?show=`), «Мои дела», «Обзор» (`?department=`, `?month=2026-12`) и его
«Скачать Excel», карточка запроса и карточка клиента, «Скачать PDF» версии коммерческого
предложения (#1514 — дела и обзор).

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, затем отметка доступа
(`sales.require_view`, 404 без неё или при выключенном разделе). Действия — `sales_api.py`,
после действия JS перезагружает страницу. Отбор — `?show=`, канал — `?source=`, вид — `?kind=`;
незнакомое значение отбора не ломает страницу, а показывает все. `?client=<id>` открывает
«Добавить запрос» с этим клиентом (кнопка «Новый запрос» карточки клиента); `?news=<id>` у
«Клиентов» и «Моих дел» — форму, заполненную из новости города (`sales_news.py`).
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.sales import api as sales_api
from hospitality.platform.files import attachment_disposition
from hospitality.platform.staff_team import list_tenant_members
from hospitality.staff_portal import (
    pages,
    sales,
    sales_calendar,
    sales_card,
    sales_draft,
    sales_mail,
    sales_money,
    sales_news,
    sales_overview_view,
    sales_tasks_view,
    sales_timeline,
    sales_views,
)

router = APIRouter(tags=["staff-portal"])

_SHOWS: Final = frozenset(key for key, _ in sales_views.FILTERS)
# Пределы полей «Что помнить» клиента и «Что сделать» дела — заготовка из новости города.
_MAX_REMEMBER: Final = 2000
_MAX_TASK_TEXT: Final = 500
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
    request: Request, tenant_slug: str, q: str = "", kind: str = "", news: str | None = None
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
            remember=await sales_news.news_text(actor, news, _MAX_REMEMBER),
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
    read = await sales_api.get_inquiry(actor, inquiry_id)  # карточка выше уже проверила доступ
    context.update(await sales_mail.mail_context(result, actor, config, read))
    context.update(await sales_draft.draft_context(result, actor, read))
    context.update(await sales_tasks_view.card_tasks_context(result, actor, config, read))
    contacts = (
        await sales_api.list_contacts(actor, read.client_id) if read.client_id is not None else []
    )
    context.update(
        await sales_timeline.timeline_context(
            actor,
            config,
            read,
            await sales_views.member_names(result),
            contacts,
            sales_views.base_path(result),
        )
    )
    return await pages.hotel_page(result, "sales_inquiry.html", **context)


@router.get(
    "/{tenant_slug}/sales/tasks",
    response_class=HTMLResponse,
    summary="«Продажи»: мои дела — просроченные и на сегодня (spec 0098 §8)",
)
async def sales_tasks_page(request: Request, tenant_slug: str, news: str | None = None) -> Response:
    """Свои, замещаемого и, у руководителя, задачи отдела без исполнителя."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    context = sales_views.page_context(result, actor, config, sales_views.TAB_TASKS)
    text = await sales_news.news_text(actor, news, _MAX_TASK_TEXT)
    context.update(await sales_tasks_view.tasks_context(result, actor, config, text=text))
    context.update(await sales_calendar.calendar_context(actor, config))
    return await pages.hotel_page(result, "sales.html", **context)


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
    client = await sales_api.get_client(actor, client_id)  # карточка выше уже проверила доступ
    clients = await sales_api.list_clients(actor)
    context.update(
        await sales_timeline.client_merge_context(
            actor, client, clients, sales_views.base_path(result)
        )
    )
    return await pages.hotel_page(result, "sales_client.html", **context)


@router.get(
    "/{tenant_slug}/sales/money",
    response_class=HTMLResponse,
    summary="«Продажи»: деньги отдела — поступления, подтверждение, задолженность (spec 0107 §5)",
)
async def sales_money_page(
    request: Request, tenant_slug: str, dept: str | None = None, show: str | None = None
) -> Response:
    """Не ведёт отдел, не видит его денег и не подтверждает оплату — 404, как без отметки."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    context = sales_views.page_context(result, actor, config, sales_views.TAB_MONEY)
    context.update(await sales_money.tab_context(result, actor, config, department=dept, show=show))
    context.update(
        memos_api=f"/staff/{result.tenant_slug}/api/sales/receipts",
        confirm_messages=sales_card.CONFIRM_MESSAGES,
        signature_href="#",
    )
    return await pages.hotel_page(result, "sales.html", **context)


@router.get(
    "/{tenant_slug}/sales/quotes/{quote_id}.pdf",
    summary="«Продажи»: PDF версии коммерческого предложения (spec 0106 §5)",
    include_in_schema=False,
)
async def sales_quote_pdf(request: Request, tenant_slug: str, quote_id: uuid.UUID) -> Response:
    """Вложением, без кэша: в листе контактное лицо клиента. «Смотрит» — 403 ERR-SALES-006,
    чужой отдел — 404, бланк не настроен — 409 ERR-SALES-034 (проверяет модуль)."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await sales.require_view(result)
    actor = await sales.actor_of(result)
    pdf = await sales_api.render_quote_pdf(actor, quote_id)
    return Response(
        content=pdf.content,
        media_type=pdf.content_type,
        headers={
            "Content-Disposition": attachment_disposition(pdf.filename),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _overview_department(
    actor: sales_api.SalesActor, value: str | None
) -> sales_api.SalesDepartment:
    """Отдел обзора: названный, если в нём есть `finance`, иначе первый такой; нет — 404."""
    departments = sales_overview_view.finance_departments(actor)
    if not departments:
        raise HTTPException(status_code=404)
    return next((d for d in departments if d.value == value), departments[0])


@router.get(
    "/{tenant_slug}/sales/overview",
    response_class=HTMLResponse,
    summary="«Продажи»: обзор отдела за месяц (spec 0098 §8)",
)
async def sales_overview_page(
    request: Request, tenant_slug: str, department: str | None = None, month: str | None = None
) -> Response:
    """Без `finance` ни в одном отделе — 404, как без отметки."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    chosen = _overview_department(actor, department)
    context = sales_views.page_context(result, actor, config, sales_views.TAB_OVERVIEW)
    context.update(
        await sales_overview_view.overview_context(
            result, actor, config, chosen, sales_overview_view.parse_month(month, config)
        )
    )
    return await pages.hotel_page(result, "sales.html", **context)


@router.get(
    "/{tenant_slug}/sales/overview.csv",
    summary="«Продажи»: «Скачать Excel» — обзор и запросы месяца (spec 0098 §8)",
    include_in_schema=False,
)
async def sales_overview_file(
    request: Request, tenant_slug: str, department: str | None = None, month: str | None = None
) -> Response:
    """Файл не хранится; выгрузка — строка журнала изменений (`finance`, spec 0108 §3)."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    chosen = _overview_department(actor, department)
    data = await sales_api.department_overview(
        actor, chosen, sales_overview_view.parse_month(month, config)
    )
    await sales_api.record_export(
        actor, sales_api.ExportKind.FINANCE, len(data.inquiries), department=chosen
    )
    names = {m.user_id: m.display_name for m in await list_tenant_members(result.tenant_id)}
    filename = sales_overview_view.CSV_NAME.format(
        department=chosen.value, month=f"{data.month:%Y-%m}"
    )
    return Response(
        content=sales_overview_view.overview_csv(data, config, names),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": attachment_disposition(filename),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
