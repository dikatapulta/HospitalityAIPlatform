"""Действия раздела «Группа» карточки «Продаж» (spec 0098 §6, #1515); зовёт `static/sales.js`,
раздел карточки — `sales_group.py`.

Канон JSON-действий — `sales_api.py` (CSRF-щит и отметка, `sales.action`); полномочие
проверяет модуль: видит, но не вправе — 403 ERR-SALES-006, не группа или прежняя версия
списка — 409 ERR-SALES-002, срок в прошлом — 422 ERR-SALES-007, службы листа не настроены —
409 ERR-SALES-008. «Загрузить список» — канон приёма файла `timesheet_files_api.py`:
CSRF-щит загрузки и отметка до чтения тела (`sales.upload_action`), тело — только
`read_upload_form` с потолком 10 МБ; файл не хранится — модуль разбирает его в песочнице,
байты живут до конца запроса; не прочитан — 422 ERR-SALES-004. «Отправить службам» после
записи версии шлёт пуш получателям (`sales_sheets.notify_sheet`); без изменений — без пуша.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request

from hospitality.modules.sales import api as sales_api
from hospitality.platform.file_content import DOCUMENT_MAX_BYTES
from hospitality.platform.files import ERR_FILE_TOO_LARGE
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import sales, sales_sheets

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}
# Файл до 10 МБ и обёртка multipart (граница, заголовки части).
_FILE_BODY_BYTES: Final = DOCUMENT_MAX_BYTES + 64 * 1024


@router.post(
    "/sales/inquiries/{inquiry_id}/group/deadlines",
    summary="Продажи: сроки группы рукой; пусто — по правилу отеля (spec 0098 §6)",
)
async def set_sales_group_deadlines(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.GroupDeadlinesWrite
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.set_group_deadlines(actor, inquiry_id, body)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/rooming",
    summary="Продажи: «Загрузить список» гостей группы — новая версия (spec 0098 §6)",
)
async def upload_sales_rooming(request: Request, inquiry_id: uuid.UUID) -> dict[str, object]:
    """Один файл .xlsx или .csv; тот же список, что последняя версия, — без новой версии."""
    _, _, actor = await sales.upload_action(request)
    try:
        form = await read_upload_form(request, max_body_bytes=_FILE_BODY_BYTES, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise AppError(
            code=ERR_FILE_TOO_LARGE, message="File is over 10 MB", status_code=413
        ) from exc
    except UploadFormError as exc:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="The form could not be read", status_code=422
        ) from exc
    if len(form.files) != 1:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="Exactly one file is expected", status_code=422
        )
    version = await sales_api.upload_rooming(actor, inquiry_id, form.files[0].data)
    return {"ok": True, "version": version.version, "created": version.created}


@router.post(
    "/sales/inquiries/{inquiry_id}/rooming/pms",
    summary="Продажи: отметка PMS по строкам списка гостей (spec 0098 §6)",
)
async def mark_sales_rooming_pms(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.PmsMark
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_rooming_pms(actor, inquiry_id, body)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/sheet",
    summary="Продажи: «Отправить службам» лист заезда группы (spec 0098 §6)",
)
async def send_sales_sheet(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.SheetInput
) -> dict[str, object]:
    staff, _, actor = await sales.action(request)
    sheet = await sales_api.send_sheet(actor, inquiry_id, body)
    if sheet.created:
        await sales_sheets.notify_sheet(staff, sheet)
    return {"ok": True, "version": sheet.version, "created": sheet.created}
