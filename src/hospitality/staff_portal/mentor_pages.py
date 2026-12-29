"""Страницы раздела «Наставник» (`readme/mentor.md`): вкладки «Наставника» и
«Предложить идею» — каждая одним маршрутом, контекст собирают `mentor.py` и `ideas.py`.

Канон авторизации и рендера — `pages.py`; действия — `mentor_api.py` и `ideas_api.py`.
Нет отметки согласия сотрудника на получателя раздела — «Раздел закрыт» (spec 0082).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import ai_consent, browser, ideas, mentor, mentor_translation, pages

router = APIRouter(tags=["staff-portal"])


@router.get(
    "/{tenant_slug}/mentor",
    response_class=HTMLResponse,
    summary="«Наставник»: вопросы по кодексу, «Тренировка», кодекс (spec 0048, #492)",
)
@router.get("/{tenant_slug}/mentor/{tab}", response_class=HTMLResponse, include_in_schema=False)
async def mentor_page(request: Request, tenant_slug: str, tab: str = "ask") -> Response:
    """Вкладка «Наставника» (`mentor.TABS`): чат «Спросить» и «Тренировка», «Кодекс»,
    «Где ошибаются» (старшему и менеджеру). Раздел выключен у отеля или вкладки
    нет — 404. Поток ответа и действия — `mentor_api.py`."""
    del tenant_slug
    result = await pages.page_context(request, mentor.page_role(tab))
    if isinstance(result, Response):
        return result
    try:
        template, context = await mentor.build_page(result, tab)
    except ai_consent.AiConsentMissingError as missing:
        return await _closed_page(result, missing)
    page = await pages.hotel_page(result, template, **context)
    if "voice" in context:  # озвучка играется blob-адресом (spec 0110 §5)
        page.headers["Content-Security-Policy"] = browser.VOICE_PAGE_CSP
    return page


@router.get(
    "/{tenant_slug}/mentor/codex/translation",
    response_class=HTMLResponse,
    summary="«Наставник»: вид «Перевод» кодекса на казахский — менеджеру (spec 0116 §4, #1619)",
)
async def mentor_translation_page(
    request: Request,
    tenant_slug: str,
    show: Annotated[str, Query(max_length=16)] = "pending",
) -> Response:
    """Русский и казахский текст статей рядом и отметка «Перевод проверен» — только менеджеру
    и только при `TenantConfig.mentor_kazakh_enabled`, иначе 404. Действие —
    `mentor_translation_api.py`."""
    del tenant_slug
    result = await pages.page_context(request, mentor.manager_role)
    if isinstance(result, Response):
        return result
    try:
        _, context = await mentor.build_page(result, "codex")
    except ai_consent.AiConsentMissingError as missing:
        return await _closed_page(result, missing)
    config = await mentor.require_section(result)
    context.update(
        await mentor_translation.translation_context(result, config, context["codex"], show)
    )
    return await pages.hotel_page(result, "mentor_translation.html", **context)


@router.get(
    "/{tenant_slug}/ideas",
    response_class=HTMLResponse,
    summary="«Предложить идею»: идея разработчику, интервью служб, «Все идеи» (spec 0071, #871)",
)
@router.get("/{tenant_slug}/ideas/{tab}", response_class=HTMLResponse, include_in_schema=False)
async def ideas_page(
    request: Request,
    tenant_slug: str,
    tab: str = "new",
    show: Annotated[str | None, Query()] = None,
) -> Response:
    """Вкладка «Предложить идею» (`ideas.TABS`): «Новая идея» и «Мои идеи» — любому уровню,
    «Интервью» — старшему и менеджеру, «Все идеи» — суперадмину (`?show=all` — и
    разобранные). Раздел выключен у отеля или вкладки нет — 404. Действия — `ideas_api.py`."""
    del tenant_slug
    result = await pages.page_context(request, ideas.page_role(tab))
    if isinstance(result, Response):
        return result
    try:
        template, context = await ideas.build_page(result, tab, show_all=show == "all")
    except ai_consent.AiConsentMissingError as missing:
        return await _closed_page(result, missing)
    return await pages.hotel_page(result, template, **context)


async def _closed_page(staff: StaffContext, missing: ai_consent.AiConsentMissingError) -> Response:
    """403 «Раздел закрыт»: нет отметки согласия на получателя раздела (spec 0082 §2.3)."""
    return await pages.hotel_page(
        staff,
        "ai_consent_closed.html",
        status_code=403,
        tenant_name=staff.tenant_name,
        tenant_slug=staff.tenant_slug,
        **ai_consent.closed_context(missing.section),
    )
