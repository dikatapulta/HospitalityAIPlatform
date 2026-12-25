"""JSON-действия дел и планов «Продаж» (spec 0098 §8, #1514); зовёт `static/sales.js`.

Канон — `sales_api.py`: CSRF-щит и отметка (`sales.action`), тело — схема модуля
(`extra="forbid"`). Полномочие проверяет модуль: задача другому — `assign`, план — `settings`
(иначе 403 ERR-SALES-006), срок в прошлом — 422 ERR-SALES-007, чужое — 404 ERR-SALES-001.
Ответ — `{"ok": true}`.

«Загрузить отчёт о рынке» (spec 0100 §8, #1525) — канон приёма файла `sales_group_api.py`:
CSRF-щит загрузки и отметка до чтения тела (`sales.upload_action`), тело — `read_upload_form`
с потолком порта; файл не хранится. Не руководитель отдела номеров — 403 ERR-SALES-006, файл
не разобран — 422 ERR-SALES-060 с причиной в `details`, выключатель выключен — 404 ERR-SALES-001.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request

from hospitality.modules.sales import api as sales_api
from hospitality.platform.files import ERR_FILE_TOO_LARGE
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.ports.market_report import MARKET_REPORT_MAX_BYTES
from hospitality.staff_portal import sales

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}
# Файл до потолка порта и обёртка multipart (граница, заголовки части).
_MARKET_BODY_BYTES: Final = MARKET_REPORT_MAX_BYTES + 64 * 1024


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


@router.post(
    "/sales/market-report",
    summary="Продажи: «Загрузить отчёт о рынке» — числа отеля и рынка (spec 0100 §8)",
)
async def upload_sales_market_report(request: Request) -> dict[str, bool]:
    """Один файл отчёта; хранятся числа, файл — нет."""
    _, _, actor = await sales.upload_action(request)
    if not sales_api.market_report_enabled():
        # Выключатель — до чтения тела: тёмный маршрут не принимает 5 МБ, чтобы ответить 404.
        raise AppError(
            code=sales_api.ERR_SALES_NOT_FOUND, message="Market report not found", status_code=404
        )
    try:
        form = await read_upload_form(request, max_body_bytes=_MARKET_BODY_BYTES, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise AppError(
            code=ERR_FILE_TOO_LARGE, message="File is over 5 MB", status_code=413
        ) from exc
    except UploadFormError as exc:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="The form could not be read", status_code=422
        ) from exc
    if len(form.files) != 1:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="Exactly one file is expected", status_code=422
        )
    await sales_api.upload_market_report(actor, form.files[0].data)
    return _OK
