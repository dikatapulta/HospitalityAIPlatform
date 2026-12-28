"""Страницы Welcome-тренинга `…/welcome` (spec 0118 §11): любой уровень, флаг выключен — 404.

Канон авторизации и рендера — `pages.py`; контекст — `welcome.py`, действия — `welcome_api.py`.
Шаг ушёл с новой редакцией или курс не загружен — не ошибка, а список шагов: ссылка могла
остаться в открытой вкладке. Фото курса и людей — только вошедшему сотруднику этого отеля.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform import cabinet_sections
from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import TenantConfig
from hospitality.platform.files import file_response
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.staff_portal import mentor, pages, welcome, welcome_manage

router = APIRouter(prefix="/{tenant_slug}/welcome", tags=["staff-portal"])

_GONE = frozenset(
    {mentor_api.ERR_MENTOR_WELCOME_MISSING, mentor_api.ERR_MENTOR_WELCOME_UNAVAILABLE}
)

type _Build = Callable[[StaffContext, TenantConfig], Awaitable[dict[str, Any]]]


async def _page(request: Request, template: str, build: _Build) -> Response:
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await welcome.require_section(result)
    try:
        context = await build(result, config)
    except AppError as error:
        if error.code not in _GONE:
            raise
        return RedirectResponse(welcome.base_path(result.tenant_slug), status_code=303)
    mentor_open = mentor.open_for(result, config) and cabinet_sections.is_open(
        config, CabinetSection.MENTOR
    )
    context["mentor_href"] = mentor.base_path(result.tenant_slug) if mentor_open else None
    return await pages.hotel_page(result, template, **context)


@router.get("", response_class=HTMLResponse, summary="Welcome-тренинг: шаги (spec 0118, #1886)")
async def course_page(request: Request, tenant_slug: str) -> Response:
    """Список своих шагов, проверка и первая неделя; курс не загружен — так и сказано. Менеджеру
    и старшему — ещё вход на их экраны."""
    del tenant_slug

    async def build(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
        del config
        manage = await welcome_manage.entry(staff)
        return {**await welcome.course_context(staff), "manage": manage}

    return await _page(request, "welcome.html", build)


@router.get("/now", include_in_schema=False)
async def now(request: Request, tenant_slug: str) -> Response:
    """Туда, где сотрудник остановился: сюда ведут вход в кабинет и карточка «Обзора»."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await welcome.require_section(result)
    return RedirectResponse(await welcome.now_path(result), status_code=303)


@router.get("/start", response_class=HTMLResponse, summary="Welcome-тренинг: начало (#1886)")
async def start_page(request: Request, tenant_slug: str) -> Response:
    """Приветствие и вопрос «кем и где вы работаете», если у курса есть дорожки."""
    del tenant_slug
    return await _page(request, "welcome_start.html", lambda staff, _: welcome.start_context(staff))


@router.get(
    "/steps/{step_key}", response_class=HTMLResponse, summary="Welcome-тренинг: шаг (#1886)"
)
async def step_page(request: Request, tenant_slug: str, step_key: str) -> Response:
    """Карточки шага; шага нет на своих дорожках — список шагов."""
    del tenant_slug
    return await _page(
        request, "welcome_step.html", lambda staff, _: welcome.step_context(staff, step_key)
    )


@router.get("/test", response_class=HTMLResponse, summary="Welcome-тренинг: проверка (#1886)")
async def test_page(request: Request, tenant_slug: str) -> Response:
    """«Проверь себя»: открывается после всех своих шагов."""
    del tenant_slug
    return await _page(request, "welcome_test.html", welcome.test_context)


@router.get("/week", response_class=HTMLResponse, summary="Welcome-тренинг: первая неделя (#1886)")
async def week_page(request: Request, tenant_slug: str) -> Response:
    """Дела первой недели: отмечает сотрудник, подтверждает другой человек."""
    del tenant_slug
    return await _page(request, "welcome_week.html", lambda staff, _: welcome.week_context(staff))


@router.get("/photos/{file_id}", include_in_schema=False)
async def photo(request: Request, tenant_slug: str, file_id: uuid.UUID) -> Response:
    """Фото курса или человека карточки «Люди»; файл, которого курс не показывает, — 404
    ERR-MENTOR-013: по id чужого файла узла его здесь не получить."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await welcome.require_section(result)
    return file_response(await mentor_api.read_welcome_photo(file_id))
