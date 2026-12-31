"""Страницы раздела «Служебные записки» (`readme/memos.md`): вкладки с поиском, карточка
записи и её вложения (§5.2), страница печати, форма черновика; объяснительные — требование,
его фото, черновик и «Дополнить» (PR 5б); «Шаблоны записок» менеджера (PR 6); «Архив»
хранителя (#1214). Контекст собирают `memos.py` («Моя подпись»), `memos_list.py` (вкладки
и список рядом с карточкой, с `memos_search.py`), `memos_card.py` (с `memos_attachments.py`),
`memos_print.py` (с `memos_print_files.py`), `memos_explanations.py`, `memos_demands.py`,
`memos_templates.py`, `memos_logo.py` и `memos_archive.py`.

Канон авторизации и рендера — `pages.py`; действия — `memos_actions_api.py` и
`memo_signature_api.py`. Маршруты записи (`new`, `{id}`) объявлены раньше вкладки:
иначе `…/memos/new` попал бы во вкладку `new` и ответил 404.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.modules.memos import api as memos_api
from hospitality.platform.files import file_response
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import (
    browser,
    budgets_purchase_memo,
    cabinet_mark,
    memos,
    memos_archive,
    memos_assignments,
    memos_card,
    memos_demands,
    memos_explanations,
    memos_list,
    memos_logo,
    memos_print,
    memos_print_files,
    memos_search,
    memos_templates,
    pages,
)
from hospitality.staff_portal.memos_people import can_demand

router = APIRouter(tags=["staff-portal"])
logger = get_logger(module=__name__)


async def _page_with_signatures(
    staff: StaffContext, template: str, context: dict[str, Any]
) -> Response:
    """Страница, где стоят образцы подписей: снимок подписи — `data:`-картинка (§4.1)."""
    page = await pages.hotel_page(staff, template, **context)
    page.headers["Content-Security-Policy"] = browser.SIGNATURE_PAGE_CSP
    return page


@router.get("/{tenant_slug}/memos/new", response_class=HTMLResponse, include_in_schema=False)
async def memo_new(request: Request, tenant_slug: str) -> Response:
    """Новый черновик — любому уровню (§3.1)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    context = {
        **await memos.tabs_context(result, None),
        **await memos_card.draft_context(result, config, None),
    }
    return await pages.hotel_page(result, "memo_draft.html", **context)


@router.get("/{tenant_slug}/memos/templates", response_class=HTMLResponse, include_in_schema=False)
async def memo_templates(request: Request, tenant_slug: str) -> Response:
    """«Шаблоны записок» — только менеджеру (§8); остальным — 404, как у «Затребовать»."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    if not memos.manages_templates(result):
        raise HTTPException(status_code=404)
    context = {
        **await memos_templates.page_context(result, config),
        **memos_logo.card_context(result, config),
        **cabinet_mark.card_context(result, config),
    }
    return await pages.hotel_page(result, "memo_templates.html", **context)


@router.get("/{tenant_slug}/memos/archive", response_class=HTMLResponse, include_in_schema=False)
async def memo_archive(request: Request, tenant_slug: str) -> Response:
    """«Архив» — только действующему хранителю и суперадмину отеля (spec 0088 §3, #1358);
    остальным, менеджеру тоже, — 404, как неизвестный адрес."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    if not await memos_api.is_archive_keeper(result):
        raise HTTPException(status_code=404)
    context = await memos_archive.page_context(result, config)
    return await pages.hotel_page(result, "memo_archive.html", **context)


@router.get("/{tenant_slug}/memos/logo/{file_id:uuid}", include_in_schema=False)
async def memo_logo(request: Request, tenant_slug: str, file_id: uuid.UUID) -> Response:
    """Логотип печатного листа (§5.1) — любому уровню: печатает любой участник записки.
    Отдаётся только файл, что сейчас стоит логотипом (`memos_logo.read_logo`)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    return file_response(await memos_logo.read_logo(config, file_id))


@router.get(
    "/{tenant_slug}/memos/explanations/new", response_class=HTMLResponse, include_in_schema=False
)
async def explanation_new(
    request: Request, tenant_slug: str, demand: uuid.UUID | None = None
) -> Response:
    """Новая объяснительная — любому уровню: по требованию (`?demand=`, только сотруднику
    после «Получил(а)») или адресату по своей инициативе (§6)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    context = {
        **await memos.tabs_context(result, None),
        **await memos_explanations.new_context(result, demand),
    }
    return await pages.hotel_page(result, "memo_explanation.html", **context)


@router.get(
    "/{tenant_slug}/memos/demands/new", response_class=HTMLResponse, include_in_schema=False
)
async def demand_new(request: Request, tenant_slug: str) -> Response:
    """«Затребовать объяснение» — `senior` и `manager` (§6); остальным — 404."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    if not can_demand(result):
        raise HTTPException(status_code=404)
    context = await memos_demands.new_context(result)
    return await pages.hotel_page(result, "memo_demand_new.html", **context)


@router.get(
    "/{tenant_slug}/memos/demands/{demand_id:uuid}",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def demand_page(request: Request, tenant_slug: str, demand_id: uuid.UUID) -> Response:
    """Требование — затребовавшему и сотруднику; чужое — ERR-MEMO-001 (404)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    context = await memos_demands.page_context(result, demand_id, config.tzinfo)
    return await pages.hotel_page(result, "memo_demand.html", **context)


@router.get(
    "/{tenant_slug}/memos/demands/{demand_id:uuid}/photo",
    include_in_schema=False,
)
async def demand_photo(request: Request, tenant_slug: str, demand_id: uuid.UUID) -> Response:
    """Фото требования — тем же двоим (модуль); выдача — `file_response` узла:
    картинка, `no-store`, `nosniff`, `CSP: sandbox`. Открытие — строка лога с id."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    stored = await memos_api.read_demand_photo(result, demand_id)
    logger.info(
        "staff.memo_demand_photo_read", demand_id=str(demand_id), user_id=str(result.user_id)
    )
    return file_response(stored)


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}/attachments/{attachment_id:uuid}",
    include_in_schema=False,
)
async def memo_attachment(
    request: Request, tenant_slug: str, memo_id: uuid.UUID, attachment_id: uuid.UUID
) -> Response:
    """Вложение записки (§5.2) — тому, кто видит карточку (модуль); иначе ERR-MEMO-001.
    Выдача — `file_response` узла: фото — просмотром, PDF, Word и Excel — скачиванием
    с настоящим именем, `no-store`. Раздел выключен — 404; флаг приёма выдачу не держит.
    Открытие — строка лога с id."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    stored = await memos_api.read_attachment(result, memo_id, attachment_id)
    logger.info(
        "staff.memo_attachment_read",
        memo_id=str(memo_id),
        attachment_id=str(attachment_id),
        user_id=str(result.user_id),
    )
    return file_response(stored)


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}/attachments/{attachment_id:uuid}/sheets",
    include_in_schema=False,
)
async def memo_attachment_sheets(
    request: Request,
    tenant_slug: str,
    memo_id: uuid.UUID,
    attachment_id: uuid.UUID,
    view: bool = False,
) -> Response:
    """Листы вложения для печати за запиской (§5.2, #1879), с `?view=1` — для окна просмотра на
    карточке (#1907) — тому же, кому и само вложение, и только у отправленной записки; иначе
    ERR-MEMO-001. Ответ не кэшируется, в логе — id."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    attachment = await memos_api.read_attachment_to_print(result, memo_id, attachment_id)
    answer = await memos_print_files.attachment_sheets(attachment, view=view)
    logger.info(
        "staff.memo_attachment_viewed" if view else "staff.memo_attachment_printed",
        memo_id=str(memo_id),
        attachment_id=str(attachment_id),
        user_id=str(result.user_id),
        sheets=len(answer.sheets),
    )
    return Response(
        answer.to_json(),
        media_type="application/json",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}/edit", response_class=HTMLResponse, include_in_schema=False
)
async def memo_edit(request: Request, tenant_slug: str, memo_id: uuid.UUID) -> Response:
    """Правка своего черновика — записки или объяснительной; чужой или отправленный — 404.
    Закупка у отеля с бюджетами — своей формой (spec 0093 §4)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    card = await memos_card.own_draft(result, memo_id)
    if card.kind is memos_api.MemoKind.EXPLANATION:
        context = {
            **await memos.tabs_context(result, None),
            **await memos_explanations.edit_context(result, card),
        }
        return await pages.hotel_page(result, "memo_explanation.html", **context)
    form = await budgets_purchase_memo.edit_path(result, config, card)
    if form is not None:
        return RedirectResponse(form, status_code=303)
    draft = await memos_card.draft_context(result, config, card)
    context = {**await memos.tabs_context(result, None), **draft}
    return await pages.hotel_page(result, "memo_draft.html", **context)


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}/supplement",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def explanation_supplement(
    request: Request, tenant_slug: str, memo_id: uuid.UUID
) -> Response:
    """«Дополнить» свою поданную объяснительную (§6.4); иное — 404."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    await memos.require_section(result)
    context = {
        **await memos.tabs_context(result, None),
        **await memos_explanations.supplement_context(result, memo_id),
    }
    return await pages.hotel_page(result, "memo_explanation.html", **context)


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}/print",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def memo_print(
    request: Request, tenant_slug: str, memo_id: uuid.UUID, edition: int | None = None
) -> Response:
    """Страница печати отправленной записи — участнику; черновик и чужая — 404; `?edition=k` — лист
    прежней редакции с подписями под ней (spec 0095 §5.2). Открытие
    пишет строку журнала просмотров (модуль), как карточка."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    context = await memos_print.print_context(result, memo_id, config, edition)
    page = await _page_with_signatures(result, "memo_print.html", context)
    if context["files"]:  # листы приложений — картинки, которые собрал скрипт страницы
        page.headers["Content-Security-Policy"] = browser.SIGNATURE_AND_FILES_PAGE_CSP
    return page


@router.get(
    "/{tenant_slug}/memos/{memo_id:uuid}", response_class=HTMLResponse, include_in_schema=False
)
async def memo_card(request: Request, tenant_slug: str, memo_id: uuid.UUID) -> Response:
    """Карточка записи — только участнику; чужая — ERR-MEMO-001 (404). Открытие
    отправленной пишет строку журнала просмотров (модуль). Слева — тот же список, из
    которого её открыли: вкладка и поиск в параметрах адреса (`memos_list.beside_card`)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    config = await memos.require_section(result)
    card = await memos_card.card_context(result, memo_id, config)
    beside = await memos_list.beside_card(result, memo_id, config.tzinfo, request.query_params)
    strip = await budgets_purchase_memo.card_strip(
        result, config, memo_id, is_signer=card["is_signer"], can_sign=card["actions"]["sign"]
    )
    context = {**beside, **card, "purchase_budget": strip}
    page = await _page_with_signatures(result, "memo_card.html", context)
    if card["attachments"] and card["attachments"]["sheets"]:  # листы файла в окне просмотра
        page.headers["Content-Security-Policy"] = browser.SIGNATURE_AND_FILES_PAGE_CSP
    return page


@router.get(
    "/{tenant_slug}/memos",
    response_class=HTMLResponse,
    summary="«Служебные записки»: записки, подпись (spec 0077, #936)",
)
@router.get("/{tenant_slug}/memos/{tab}", response_class=HTMLResponse, include_in_schema=False)
async def memos_page(request: Request, tenant_slug: str, tab: str | None = None) -> Response:
    """Вкладка раздела (`memos.TABS`, «Мои поручения») — любому уровню, только своё. Без
    вкладки — первая («Ждут меня»). Раздел выключен у отеля или вкладки нет — 404. Поиск и фильтры
    реестра — параметры запроса (`memos_search.parse_filter`)."""
    del tenant_slug
    result = await pages.page_context(request, memos.any_role)
    if isinstance(result, Response):
        return result
    tab = tab or next(iter(memos.TABS))
    if tab == memos.ASSIGNMENTS_TAB:  # «Мои поручения» (spec 0095 §5.1) — только своё
        config = await memos.require_section(result)
        context = await memos_assignments.page_context(result, config.tzinfo)
        return await pages.hotel_page(result, "memo_assignments.html", **context)
    if tab not in memos.TABS:
        raise HTTPException(status_code=404)
    config = await memos.require_section(result)
    if tab in memos.BOXES:
        condition = memos_search.parse_filter(request.query_params)
        context = await memos_list.list_context(result, tab, config.tzinfo, condition)
        return await pages.hotel_page(result, "memo_list.html", **context)
    context = await memos.signature_page(result, config, request.headers.get("user-agent", ""))
    return await _page_with_signatures(result, "memo_signature.html", context)
