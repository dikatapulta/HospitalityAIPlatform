"""JSON-действия дел и планов «Продаж» (spec 0098 §8, #1514); зовёт `static/sales.js`.

Канон — `sales_api.py`: CSRF-щит и отметка (`sales.action`), тело — схема модуля
(`extra="forbid"`). Полномочие проверяет модуль: задача другому — `assign`, план — `settings`
(иначе 403 ERR-SALES-006), срок в прошлом — 422 ERR-SALES-007, чужое — 404 ERR-SALES-001.
Ответ — `{"ok": true}`.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request

from hospitality.modules.sales import api as sales_api
from hospitality.staff_portal import sales

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}


@router.post("/sales/tasks", summary="Продажи: поставить задачу (spec 0098 §8)")
async def add_sales_task(request: Request, body: sales_api.TaskCreate) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.create_task(actor, body)
    return _OK


@router.post("/sales/tasks/{task_id}/done", summary="Продажи: задача сделана")
async def complete_sales_task(request: Request, task_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.complete_task(actor, task_id)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/first-reply",
    summary="Продажи: «Ответил клиенту» — первый ответ (spec 0098 §7)",
)
async def record_sales_first_reply(request: Request, inquiry_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.record_first_reply(actor, inquiry_id)
    return _OK


@router.post("/sales/targets", summary="Продажи: план менеджера на месяц (spec 0098 §8)")
async def set_sales_target(request: Request, body: sales_api.TargetSet) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.set_target(actor, body)
    return _OK
