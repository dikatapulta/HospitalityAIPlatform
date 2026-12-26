"""Действия с оплатами из учётной системы (spec 0093 §7): «Загрузить оплаты», решения «Сверки»
и «Названия из учёта».

Файл — канон `timesheet_files_api.py`: CSRF-щит загрузки, флаг отеля и отметка контролёра до
чтения тела (`budgets.controller_upload`), тело — только `read_upload_form` с потолком 10 МБ, байты
живут до конца запроса. Итог — словами: их показывает `static/budgets.js`. Остальное — канон
`budgets_api.py`: право (только контролёр) проверяет модуль, не контролёру — ERR-BUDGET-001.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, Request

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.file_content import DOCUMENT_MAX_BYTES
from hospitality.platform.files import ERR_FILE_TOO_LARGE
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import budgets

router = APIRouter(prefix="/{tenant_slug}/api/budgets", tags=["staff-portal"])

# Тело: потолок файла песочницы (10 МБ) и запас на разметку multipart.
_FILE_BODY_BYTES: Final = DOCUMENT_MAX_BYTES + 64 * 1024

LOADED: Final = (
    "Оплаты загружены: новых — {added}, из них нашли свою закупку — {matched}, ждут сверки — "
    "{to_review}."
)
REPEATED: Final = "Уже были в программе — {repeated}."
CLOSED: Final = "Оплачено полностью и закрыто закупок — {closed}."
NOTHING_NEW: Final = "Новых оплат в файле нет: все уже загружены раньше."
EMPTY_FILE: Final = (
    "В файле не нашлось ни одной оплаты — проверьте, что это выгрузка оплат поставщикам."
)
FILE_TOO_LARGE: Final = "Файл оплат не загружен: он больше 10 МБ."
FORM_UNREADABLE: Final = "Файл не дошёл — выберите его ещё раз."


def import_message(result: budgets_api.ExpenseImportResult) -> str:
    """Итог загрузки словами."""
    if not result.in_file:
        parts = [EMPTY_FILE]
    elif not result.added:
        parts = [NOTHING_NEW]
    else:
        parts = [LOADED.format(**dict(result))]
        if result.repeated:
            parts.append(REPEATED.format(repeated=result.repeated))
    if result.closed:
        parts.append(CLOSED.format(closed=result.closed))
    return " ".join(parts)


async def _file(request: Request) -> bytes:
    try:
        form = await read_upload_form(request, max_body_bytes=_FILE_BODY_BYTES, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise AppError(code=ERR_FILE_TOO_LARGE, message=FILE_TOO_LARGE, status_code=413) from exc
    except UploadFormError as exc:
        raise _unreadable() from exc
    if len(form.files) != 1:
        raise _unreadable()
    return form.files[0].data


def _unreadable() -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=FORM_UNREADABLE, status_code=422)


@router.post("/expenses", summary="Бюджеты: «Загрузить оплаты» из учётной системы (spec 0093 §7)")
async def import_budget_expenses(request: Request) -> dict[str, Any]:
    """Один файл; `changed` — программа изменилась, `to_review` — сколько новых ждёт сверки."""
    staff = await budgets.controller_upload(request)
    result = await budgets_api.import_expenses(staff, await _file(request))
    return {
        "message": import_message(result),
        "changed": bool(result.added or result.closed),
        "to_review": result.to_review,
    }


@router.post("/expenses/{expense_id}/assign", summary="Бюджеты: оплату — подразделению")
async def assign_budget_expense(
    request: Request, expense_id: uuid.UUID, body: budgets_api.AssignInput
) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.assign_expense(staff, expense_id, body)
    return {"ok": True}


@router.post("/expenses/{expense_id}/confirm", summary="Бюджеты: «Подтвердить» подсказку")
async def confirm_budget_expense(request: Request, expense_id: uuid.UUID) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.confirm_expense(staff, expense_id)
    return {"ok": True}


@router.post("/expenses/{expense_id}/dismiss", summary="Бюджеты: оплата — «Это не закупка»")
async def dismiss_budget_expense(request: Request, expense_id: uuid.UUID) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.dismiss_expense(staff, expense_id)
    return {"ok": True}


@router.post("/expenses/{expense_id}/reopen", summary="Бюджеты: оплату — «Вернуть в сверку»")
async def reopen_budget_expense(request: Request, expense_id: uuid.UUID) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.reopen_expense(staff, expense_id)
    return {"ok": True}


@router.post("/name-maps", summary="Бюджеты: название из учёта → подразделение или статья")
async def set_budget_name_map(request: Request, body: budgets_api.NameMapInput) -> dict[str, str]:
    staff = await budgets.section_action(request)
    return {"id": str((await budgets_api.set_name_map(staff, body)).id)}


@router.post("/name-maps/{map_id}/remove", summary="Бюджеты: убрать сопоставление названия")
async def remove_budget_name_map(request: Request, map_id: uuid.UUID) -> dict[str, bool]:
    staff = await budgets.section_action(request)
    await budgets_api.delete_name_map(staff, map_id)
    return {"ok": True}
