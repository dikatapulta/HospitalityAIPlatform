"""Страницы раздела «Табель» (spec 0096 §6–§8): «Работники» и «Графики» (#1477 PR 1), файл
месяца для 1С (§7, #1478) и «Сверка» (§8, #1479).

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, затем отметка
доступа (`timesheet.require_view`, 404 без неё). Действия — `timesheet_api.py`, после
действия `static/timesheet.js` перезагружает страницу. Месяц и «Требует внимания» —
#1477 PR 2: до него адрес раздела ведёт на «Работников».
"""

from __future__ import annotations

import re
from datetime import date
from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.files import attachment_disposition
from hospitality.staff_portal import pages, timesheet, timesheet_views

_MONTH: Final = re.compile(r"(20\d\d)-(0[1-9]|1[0-2])")

router = APIRouter(tags=["staff-portal"])


@router.get("/{tenant_slug}/timesheet", summary="Табель (spec 0096 §6)")
async def timesheet_page(request: Request, tenant_slug: str) -> Response:
    """Адрес раздела из меню; до вкладки месяца (#1477 PR 2) — «Работники»."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await timesheet.require_view(result)
    return RedirectResponse(
        f"/staff/{result.tenant_slug}/timesheet/{timesheet_views.TAB_WORKERS}", status_code=303
    )


@router.get(
    "/{tenant_slug}/timesheet/workers",
    response_class=HTMLResponse,
    summary="Табель: работники и номера терминала без работника (spec 0096 §6)",
)
async def timesheet_workers_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    return await _tab(request, timesheet_views.TAB_WORKERS)


@router.get(
    "/{tenant_slug}/timesheet/schedules",
    response_class=HTMLResponse,
    summary="Табель: графики работы (spec 0096 §4, §6)",
)
async def timesheet_schedules_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    return await _tab(request, timesheet_views.TAB_SCHEDULES)


@router.get(
    "/{tenant_slug}/timesheet/export",
    summary="Табель месяца файлом Excel для 1С (spec 0096 §7)",
)
async def timesheet_export(
    request: Request, tenant_slug: str, month: str | None = None
) -> Response:
    """«Скачать Excel»: ведущий табель и смотрящий; `month` — «ГГГГ-ММ», без него — текущий
    месяц отеля. Файл не хранится — вложением, `no-store`."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await timesheet.require_view(result)
    if month is None:
        first = timesheet_views.hotel_today(config).replace(day=1)
    elif matched := _MONTH.fullmatch(month):
        first = date(int(matched[1]), int(matched[2]), 1)
    else:
        raise HTTPException(status_code=404)
    exported = await timesheet_api.export_month(first, actor_user_id=result.user_id)
    return Response(
        content=exported.content,
        media_type=exported.content_type,
        headers={
            "Content-Disposition": attachment_disposition(exported.filename),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/{tenant_slug}/timesheet/reconcile",
    response_class=HTMLResponse,
    summary="Табель: загрузка отметок файлом и сверки (spec 0096 §8)",
)
async def timesheet_reconcile_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    return await _tab(request, timesheet_views.TAB_RECONCILE)


async def _tab(request: Request, tab: str) -> Response:
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await timesheet.require_view(result)
    context = await timesheet_views.page_context(result, config, tab)
    return await pages.hotel_page(result, "timesheet.html", **context)
