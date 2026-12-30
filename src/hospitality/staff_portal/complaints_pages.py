"""Страницы раздела «Жалобы» (spec 0119 §3, §7; #1938): список, дело, фото, «Записать жалобу».

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, дальше решает раздел
(`complaints.require_reader`) и сам домен — чужому 404, как у несуществующего дела. Действия —
`complaints_api.py`.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.feedback import api as feedback_api
from hospitality.platform.files import file_response
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import complaint_rights, complaints, conversations, pages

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
