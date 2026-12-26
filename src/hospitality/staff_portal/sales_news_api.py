"""JSON-действия вкладки «Новости города» (spec 0100 §7, #1524); зовёт `static/sales.js`.

Канон — `sales_mail_api.py`: CSRF-щит и отметка на каждом действии (`sales.action`), полномочие —
в модуле (не ведёт запросы — 403 ERR-SALES-006, новости нет, скрыта или вкладка выключена —
404 ERR-SALES-001, запрос из новости уже у другого отдела — 409 ERR-SALES-002).
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request

from hospitality.modules.sales import api as sales_api
from hospitality.staff_portal import sales

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}


@router.post(
    "/sales/news/{news_id}/inquiry",
    summary="Продажи: «Создать запрос» из новости города (spec 0100 §7)",
)
async def create_sales_inquiry_from_news(
    request: Request, tenant_slug: str, news_id: uuid.UUID, body: sales_api.NewsInquiry
) -> dict[str, str]:
    _, _, actor = await sales.action(request)
    inquiry_id = await sales_api.create_inquiry_from_news(actor, news_id, body)
    return {"href": f"/staff/{tenant_slug}/sales/inquiries/{inquiry_id}"}


@router.post(
    "/sales/news/{news_id}/useful",
    summary="Продажи: «Отметить полезной» новость города (spec 0100 §7)",
)
async def mark_sales_news_useful(request: Request, news_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_news_useful(actor, news_id)
    return _OK


@router.post(
    "/sales/news/{news_id}/hide", summary="Продажи: «Скрыть» новость города (spec 0100 §7)"
)
async def hide_sales_news(request: Request, news_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.hide_news(actor, news_id)
    return _OK
