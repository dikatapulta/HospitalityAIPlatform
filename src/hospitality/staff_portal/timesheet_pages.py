"""Страницы раздела «Табель» (spec 0096 §6–§8): «Табель» (месяц) и «Требует внимания» с карточкой
дня (#1477), «Работники» и «Графики» (#1477), файл месяца для 1С (§7, #1478) и «Сверка» (§8,
#1479).

Канон авторизации и рендера — `pages.py`: `page_context` с любым уровнем, затем отметка
доступа (`timesheet.require_view`, 404 без неё). Действия — `timesheet_api.py`
и `timesheet_month_api.py`, после действия JS перезагружает страницу. Месяц — `?month=ГГГГ-ММ`
(без него — текущий по поясу отеля, кривой — 404). Карточка дня — HTML-фрагмент для панели
справа (`static/timesheet_month.js`).
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.files import attachment_disposition
from hospitality.staff_portal import (
    pages,
    timesheet,
    timesheet_day,
    timesheet_month,
    timesheet_views,
)
from hospitality.staff_portal.browser import html_page
from hospitality.staff_portal.rendering import render_page

_MONTH: Final = re.compile(r"(20\d\d)-(0[1-9]|1[0-2])")

router = APIRouter(tags=["staff-portal"])


# Поиск и подразделение — строки отбора, не данные: длиннее этого — ошибка, а не запрос.
_MAX_FILTER_LENGTH: Final = 120


def _month(value: str | None, config: TenantConfig) -> date:
    """«ГГГГ-ММ» → первое число; без месяца — текущий по поясу отеля, кривой — 404."""
    if value is None or value == "":
        return timesheet_views.hotel_today(config).replace(day=1)
    if matched := _MONTH.fullmatch(value):
        return date(int(matched[1]), int(matched[2]), 1)
    raise HTTPException(status_code=404)


@router.get(
    "/{tenant_slug}/timesheet",
    response_class=HTMLResponse,
    summary="Табель месяца: работники × дни, итоги, закрытие месяца (spec 0096 §6)",
)
async def timesheet_page(
    request: Request,
    tenant_slug: str,
    month: str | None = None,
    department: str = "",
    q: str = "",
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await timesheet.require_view(result)
    query = timesheet_month.MonthQuery(
        month=_month(month, config),
        department=department.strip()[:_MAX_FILTER_LENGTH],
        search=q.strip()[:_MAX_FILTER_LENGTH],
    )
    context = await timesheet_views.page_context(result, config, timesheet_views.TAB_MONTH)
    context.update(await timesheet_month.month_context(result, config, query))
    return await pages.hotel_page(result, "timesheet.html", **context)


@router.get(
    "/{tenant_slug}/timesheet/attention",
    response_class=HTMLResponse,
    summary="Табель: дни месяца с отклонениями (spec 0096 §5 п. 4, §6)",
)
async def timesheet_attention_page(
    request: Request, tenant_slug: str, month: str | None = None
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await timesheet.require_view(result)
    query = timesheet_month.MonthQuery(month=_month(month, config))
    context = await timesheet_views.page_context(result, config, timesheet_views.TAB_ATTENTION)
    context.update(await timesheet_month.attention_context(result, config, query))
    return await pages.hotel_page(result, "timesheet.html", **context)


@router.get(
    "/{tenant_slug}/timesheet/days/{employee_id}/{work_date}",
    response_class=HTMLResponse,
    summary="Табель: карточка дня — фрагмент панели (spec 0096 §6)",
)
async def timesheet_day_card(
    request: Request, tenant_slug: str, employee_id: uuid.UUID, work_date: date
) -> Response:
    """Ведущему и смотрящему; форма «Исправить день» — только ведущему в открытом месяце.
    Работника нет или он чужой — 404 ERR-TIMESHEET-001."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await timesheet.require_view(result)
    context = await timesheet_day.day_context(result, config, employee_id, work_date)
    return html_page(render_page("_timesheet_day.html", **context))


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
