"""Файлы раздела «Табель» (spec 0096 §3, §6–8): вкладка «Сверка» (#1479) и список работников
из 1С (#1477); зовёт `static/timesheet.js`.

- «Загрузить список из Excel» на вкладке «Работники» — работники из выгрузки 1С (разбирает порт
  бухгалтерии через модуль); ответ — JSON со счётчиками, страница после него перезагружается;

- «Загрузить отметки» — отметки выгрузки программы терминалов ложатся в табель; только когда
  источник отметок отеля — файл (`timesheet_api.file_is_source`), иначе 404;
- «Загрузить выгрузку отметок» — «Сверка с программой терминалов», ничего не пишет; только
  когда источник — терминал, иначе 404;
- «Загрузить итоги ручного табеля» — «Сверка с ручным табелем» за месяц;
- причина расхождения итогов — JSON, без файла.

Канон приёма файла — `memos_logo_api.py`: CSRF-щит загрузки и право до чтения тела
(`timesheet.keeper_upload`, только ведущий табель), тело — только `read_upload_form` с потолком
10 МБ. Файл не хранится: разбирает модуль в песочнице, байты живут до конца запроса. Ответ на
файл — HTML-фрагмент итога (`_timesheet_result.html`), отказ — JSON-конверт с кодом. В логах —
только id и счётчики (их пишет модуль): табельные и номера в терминале — ПД.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.file_content import DOCUMENT_MAX_BYTES
from hospitality.platform.files import ERR_FILE_TOO_LARGE
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadForm,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import timesheet, timesheet_reconcile
from hospitality.staff_portal.browser import html_page
from hospitality.staff_portal.rendering import render_page

router = APIRouter(prefix="/{tenant_slug}/api/timesheet", tags=["staff-portal"])

# Тело: потолок файла песочницы (10 МБ) и запас на разметку multipart и поле месяца.
_FILE_BODY_BYTES: Final = DOCUMENT_MAX_BYTES + 64 * 1024
_RESULT_TEMPLATE: Final = "_timesheet_result.html"


@router.post("/employee-list", summary="Табель: загрузить список работников из 1С")
async def import_timesheet_employees(request: Request) -> dict[str, int]:
    """«Загрузить список из Excel»: один файл; итог — счётчики для надписи над таблицей."""
    staff, _ = await timesheet.keeper_upload(request)
    form = await _read_form(request)
    result = await timesheet_api.import_employees(form.files[0].data, actor_user_id=staff.user_id)
    return result.model_dump()


class ReasonBody(BaseModel):
    """Причина расхождения итогов: месяц сверки, табельный номер, причина (None — снять)."""

    model_config = ConfigDict(extra="forbid")

    month: str
    personnel_number: str
    reason: timesheet_api.TotalsReason | None


@router.post(
    "/punch-file",
    response_class=HTMLResponse,
    summary="Табель: загрузить отметки файлом программы терминалов",
)
async def load_timesheet_punch_file(request: Request) -> Response:
    staff, _ = await timesheet.keeper_upload(request)
    if not timesheet_api.file_is_source():
        raise HTTPException(status_code=404)
    form = await _read_form(request)
    loaded = await timesheet_api.load_punch_file(form.files[0].data, actor_user_id=staff.user_id)
    return _result(timesheet_reconcile.load_result(loaded))


@router.post(
    "/reconcile/clock",
    response_class=HTMLResponse,
    summary="Табель: сверка с программой терминалов",
)
async def reconcile_timesheet_clock_file(request: Request) -> Response:
    _, config = await timesheet.keeper_upload(request)
    if timesheet_api.file_is_source():
        raise HTTPException(status_code=404)
    form = await _read_form(request)
    result = await timesheet_api.reconcile_clock_file(form.files[0].data)
    return _result(timesheet_reconcile.clock_result(result, await _names(), config))


@router.post(
    "/reconcile/manual",
    response_class=HTMLResponse,
    summary="Табель: сверка с итогами ручного табеля за месяц",
)
async def reconcile_timesheet_manual_totals(request: Request) -> Response:
    await timesheet.keeper_upload(request)
    form = await _read_form(request)
    month = form.fields.get("month", "")
    date_from, date_to = _period(month)
    rows = await timesheet_api.reconcile_manual_totals(form.files[0].data, date_from, date_to)
    return _result(timesheet_reconcile.manual_result(rows, await _names(), month))


@router.post("/reconcile/reasons", summary="Табель: причина расхождения итогов ручного табеля")
async def set_timesheet_totals_reason(request: Request, body: ReasonBody) -> dict[str, bool]:
    staff, _ = await timesheet.keeper_action(request)
    date_from, date_to = _period(body.month)
    try:
        choice = timesheet_api.TotalsReasonWrite(
            date_from=date_from,
            date_to=date_to,
            personnel_number=body.personnel_number,
            reason=body.reason,
        )
    except ValidationError:
        raise _invalid("Personnel number is invalid") from None
    await timesheet_api.set_totals_reason(choice, actor_user_id=staff.user_id)
    return {"ok": True}


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


def _period(month: str) -> tuple[date, date]:
    period = timesheet_reconcile.month_period(month)
    if period is None:
        raise _invalid("Month must be YYYY-MM")
    return period


async def _read_form(request: Request) -> UploadForm:
    try:
        form = await read_upload_form(request, max_body_bytes=_FILE_BODY_BYTES, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise AppError(
            code=ERR_FILE_TOO_LARGE, message="File is over 10 MB", status_code=413
        ) from exc
    except UploadFormError as exc:
        raise _invalid("The form could not be read") from exc
    if len(form.files) != 1:
        raise _invalid("Exactly one file is expected")
    return form


async def _names() -> dict[uuid.UUID, str]:
    return {employee.id: employee.full_name for employee in await timesheet_api.list_employees()}


def _result(context: dict[str, object]) -> Response:
    return html_page(render_page(_RESULT_TEMPLATE, **context))
