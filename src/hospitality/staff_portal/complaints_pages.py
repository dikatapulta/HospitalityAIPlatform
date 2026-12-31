"""Страницы раздела «Жалобы» (spec 0119 §3, §7; #1938): список, дело, фото, «Записать жалобу»,
отчёт месяца и его Excel (#1941), листы QR формы без кода (#1940).

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, дальше решает раздел
(`complaints.require_reader`) и сам домен — чужому 404, как у несуществующего дела. Действия —
`complaints_api.py`.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.feedback import api as feedback_api
from hospitality.platform.files import attachment_disposition, file_response
from hospitality.shared.logging import get_logger
from hospitality.shared.xlsx import XLSX_CONTENT_TYPE
from hospitality.staff_portal import (
    complaint_report,
    complaint_report_file,
    complaint_rights,
    complaint_sheets,
    complaints,
    conversations,
    pages,
)

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/complaints", tags=["staff-portal"])


@router.get(
    "",
    response_class=HTMLResponse,
    summary="«Жалобы»: открытые и решённые дела — служба жалоб и менеджер (spec 0119 §7)",
)
async def complaints_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await complaints.require_reader(result)
    context = await complaints.list_context(
        result,
        config,
        tab=request.query_params.get("tab"),
        page=complaints.parse_page(request.query_params.get("page")),
    )
    return await pages.hotel_page(result, "complaints.html", **context)


@router.get(
    "/new",
    response_class=HTMLResponse,
    summary="«Записать жалобу» со слов гостя — любой сотрудник (spec 0119 §3)",
)
async def new_complaint_page(request: Request, tenant_slug: str) -> Response:
    """Раньше маршрута дела: `new` — не id. Жалобы выключены — 404."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await complaints.require_recording(result)
    context = await complaints.new_context(result, config)
    return await pages.hotel_page(result, "complaint_new.html", **context)


@router.get(
    "/report",
    response_class=HTMLResponse,
    summary="«Жалобы», вкладка «Отчёт»: месяц числами и повторы (spec 0119 §7)",
)
async def complaint_report_page(
    request: Request, tenant_slug: str, month: str | None = None
) -> Response:
    """Раньше маршрута дела, как `new`. Непонятный или будущий месяц — нынешний: ссылку с
    опечаткой мог прислать коллега."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await complaints.require_reader(result)
    today = complaint_report.hotel_today(config)
    chosen = complaint_report.parse_month(month, today) or today.replace(day=1)
    view = await complaint_report.load_month(result, config, chosen)
    context = complaint_report.report_context(result, view)
    return await pages.hotel_page(result, "complaint_report.html", **context)


@router.get(
    "/report/export",
    summary="«Скачать Excel»: отчёт месяца и список дел без слов гостя (spec 0119 §7)",
)
async def complaint_report_export(
    request: Request, tenant_slug: str, month: str | None = None
) -> Response:
    """Файл не хранится — вложением, `no-store`; непонятный месяц — 404, а не чужой файл."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await complaints.require_reader(result)
    chosen = complaint_report.parse_month(month, complaint_report.hotel_today(config))
    if chosen is None:
        raise HTTPException(status_code=404)
    view = await complaint_report.load_month(result, config, chosen)
    logger.info(
        "staff.complaint_report_exported",
        month=f"{chosen:%Y-%m}",
        complaints=view.report.total,
        user_id=str(result.user_id),
    )
    return Response(
        content=complaint_report_file.render(view),
        media_type=XLSX_CONTENT_TYPE,
        headers={
            "Content-Disposition": attachment_disposition(complaint_report_file.filename(view)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/qr",
    response_class=HTMLResponse,
    summary="«Листы QR»: форма жалобы для лифта, ресторана и других мест (spec 0119 §7)",
)
async def complaint_sheets_page(request: Request, tenant_slug: str) -> Response:
    """Раньше маршрута дела, как `new`. Форма выключена — 404: лист вёл бы в тупик."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await complaints.require_reader(result)
    context = complaint_sheets.sheets_context(result, config)
    return await pages.hotel_page(result, "complaint_sheets.html", **context)


@router.get(
    "/{complaint_id}",
    response_class=HTMLResponse,
    summary="Дело о жалобе (spec 0119 §7)",
)
async def complaint_page(request: Request, tenant_slug: str, complaint_id: str) -> Response:
    """Открытие — строка лога с id, без слов гостя (канон «Диалогов», spec 0067 §2.5)."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await complaints.require_reader(result)
    case_id = _parsed_id(complaint_id)
    context = await complaints.case_context(result, config, case_id)
    logger.info("staff.complaint_opened", complaint_id=str(case_id), user_id=str(result.user_id))
    return await pages.hotel_page(result, "complaint.html", **context)


@router.get(
    "/{complaint_id}/photos/{file_id}",
    summary="Фото при деле: служба жалоб и менеджер (spec 0119 §4)",
    include_in_schema=False,
)
async def complaint_photo(
    request: Request, tenant_slug: str, complaint_id: uuid.UUID, file_id: uuid.UUID
) -> Response:
    """Канон `requests_pages.request_photo`, но право — у дела: фото заявки видит каждый, кто
    видит карточку, а фото жалобы — нет."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    stored = await feedback_api.read_complaint_photo(
        complaint_id, file_id, by=complaint_rights.reader(result)
    )
    logger.info(
        "staff.complaint_photo_read",
        complaint_id=str(complaint_id),
        file_id=str(file_id),
        user_id=str(result.user_id),
    )
    return file_response(stored)


@router.get(
    "/{complaint_id}/conversation",
    response_class=HTMLResponse,
    summary="Диалог дела: служба жалоб и менеджер (spec 0119 §3)",
)
async def complaint_conversation_page(
    request: Request, tenant_slug: str, complaint_id: str
) -> Response:
    """Та же лента, что в «Диалогах», но дверь — дело: службе жалоб сам раздел закрыт."""
    del tenant_slug
    if not conversations.section_enabled():
        raise HTTPException(status_code=404)
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await complaints.require_reader(result)
    case = await feedback_api.get_complaint(
        _parsed_id(complaint_id), by=complaint_rights.reader(result)
    )
    context = (
        await conversations.build_feed_context(result, case.conversation_id)
        if case.conversation_id is not None
        else None
    )
    if context is None:
        raise HTTPException(status_code=404)
    context["case_href"] = complaint_rights.case_path(result.tenant_slug, case.id)
    context["case_number"] = case.number
    return await pages.hotel_page(result, "conversation.html", **context)


def _parsed_id(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise HTTPException(status_code=404) from None
