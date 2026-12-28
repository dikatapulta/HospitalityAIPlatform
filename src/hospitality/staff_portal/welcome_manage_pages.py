"""Экраны менеджера и старшего Welcome-тренинга `…/welcome/manage` (spec 0118 §13; #1886).

Канон авторизации и рендера — `pages.py`; контекст — `welcome_manage.py` и
`welcome_manage_course.py`, действия — `welcome_manage_api.py`. «Первая неделя» — старшему и
менеджеру, остальное — менеджеру (docs/RBAC.md); раздел выключен у отеля — 404. Курс не загружен —
страница так и говорит и ведёт менеджера к загрузке.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import pages, welcome, welcome_manage, welcome_manage_course

router = APIRouter(prefix="/{tenant_slug}/welcome/manage", tags=["staff-portal"])

type _Role = Callable[[Request], Awaitable[StaffContext]]
type _Build = Callable[[StaffContext, TenantConfig], Awaitable[dict[str, Any]]]


async def _page(request: Request, role: _Role, template: str, build: _Build) -> Response:
    result = await pages.page_context(request, role)
    if isinstance(result, Response):
        return result
    config = await welcome.require_section(result)
    return await pages.hotel_page(result, template, **await build(result, config))


@router.get("", response_class=HTMLResponse, summary="Welcome-тренинг: новички (spec 0118, #1886)")
async def newcomers_page(request: Request, tenant_slug: str) -> Response:
    """Кто проходит, на каком шаге, сдана ли проверка; назначить и снять — менеджеру."""
    del tenant_slug
    return await _page(
        request, pages.manager_role, "welcome_manage.html", welcome_manage.newcomers_context
    )


@router.get("/week", response_class=HTMLResponse, summary="Welcome-тренинг: дела новичков (#1886)")
async def week_page(request: Request, tenant_slug: str) -> Response:
    """Дела первой недели: менеджеру — всех новичков, старшему — своих служб."""
    del tenant_slug
    return await _page(
        request, pages.senior_role, "welcome_manage_week.html", welcome_manage.week_context
    )


@router.get("/course", response_class=HTMLResponse, summary="Welcome-тренинг: курс (#1886)")
async def course_page(request: Request, tenant_slug: str) -> Response:
    """Загруженный курс и загрузка архива — менеджеру."""
    del tenant_slug
    return await _page(
        request,
        pages.manager_role,
        "welcome_manage_course.html",
        welcome_manage_course.course_context,
    )


@router.get("/people", response_class=HTMLResponse, summary="Welcome-тренинг: люди (#1886)")
async def people_page(request: Request, tenant_slug: str) -> Response:
    """Имя и фото на карточках «Люди»: заменить или убрать без загрузки архива — менеджеру."""
    del tenant_slug
    return await _page(
        request,
        pages.manager_role,
        "welcome_manage_people.html",
        lambda staff, _: welcome_manage_course.people_context(staff),
    )


@router.get("/translation", response_class=HTMLResponse, summary="Welcome-тренинг: перевод (#1886)")
async def translation_page(request: Request, tenant_slug: str) -> Response:
    """Лист носителю языка и отметка «Перевод проверен» — менеджеру."""
    del tenant_slug
    return await _page(
        request,
        pages.manager_role,
        "welcome_manage_translation.html",
        welcome_manage_course.translation_context,
    )
