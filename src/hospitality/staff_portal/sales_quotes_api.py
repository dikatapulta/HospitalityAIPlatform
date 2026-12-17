"""JSON-действия коммерческого предложения в карточке «Продаж» (spec 0106 §4, #1642); зовёт
`static/sales.js`, раздел карточки — `sales_quotes.py`.

Канон — `sales_api.py`: CSRF-щит и отметка на каждом действии (`sales.action`), тело — схема
границы модуля. Полномочие и переход проверяет модуль: правка вне черновика — 409
ERR-SALES-030, утверждение нужно — 031, своё при втором утверждающем — 403 032, срок прошёл —
033, бланк не настроен — 034, группа без «Проверено в PMS» — 009, видит, но не вправе — 006.
Ответ — `{"ok": true}`, страница перезагружается. Отправка письмом придёт с почтой (#1516):
пока «Отправить клиенту» — отметка, что менеджер отправил PDF сам.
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
    "/sales/inquiries/{inquiry_id}/quote",
    summary="Продажи: сохранить черновик предложения (spec 0106 §3)",
)
async def save_sales_quote_draft(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.QuoteDraftInput
) -> dict[str, bool]:
    """Первой версии — создать, иначе заменить строки черновика; вне черновика — 030."""
    _, _, actor = await sales.action(request)
    await sales_api.save_quote_draft(actor, inquiry_id, body)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/availability",
    summary="Продажи: «Проверено в PMS» на нынешний расчёт (spec 0098 §5)",
)
async def mark_sales_availability(request: Request, inquiry_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_availability_checked(actor, inquiry_id)
    return _OK


@router.post("/sales/quotes/{quote_id}/submit", summary="Продажи: предложение на утверждение")
async def submit_sales_quote(request: Request, quote_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.submit_quote(actor, quote_id)
    return _OK


@router.post("/sales/quotes/{quote_id}/approve", summary="Продажи: утвердить версию предложения")
async def approve_sales_quote(
    request: Request, quote_id: uuid.UUID, body: sales_api.QuoteApproval
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.approve_quote(actor, quote_id, body)
    return _OK


@router.post("/sales/quotes/{quote_id}/return", summary="Продажи: вернуть версию на доработку")
async def return_sales_quote(
    request: Request, quote_id: uuid.UUID, body: sales_api.QuoteReturn
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.return_quote(actor, quote_id, body)
    return _OK


@router.post("/sales/quotes/{quote_id}/send", summary="Продажи: отметить «Отправлено клиенту»")
async def send_sales_quote(request: Request, quote_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.send_quote(actor, quote_id)
    return _OK


@router.post("/sales/quotes/{quote_id}/answer", summary="Продажи: ответ клиента на предложение")
async def answer_sales_quote(
    request: Request, quote_id: uuid.UUID, body: sales_api.QuoteAnswer
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_quote_answer(actor, quote_id, body)
    return _OK


@router.post(
    "/sales/quotes/{quote_id}/revise", summary="Продажи: «Изменить» или «Продлить» — новая версия"
)
async def revise_sales_quote(request: Request, quote_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.revise_quote(actor, quote_id)
    return _OK
