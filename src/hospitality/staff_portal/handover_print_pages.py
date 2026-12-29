"""Страницы печати передачи смены (spec 0103 §8, #1563) — канон страницы листа записки
(`memos_pages.memo_print`): серверная страница, на бумагу идёт только лист.

- `/handover/{id}/print` — бланк последней редакции, `?revision=N` — другой редакции, у которой
  есть лист; исправление после закрытия — «Исправление к передаче»;
- `/handover/print/blank` — «Пустой бланк», вид — `?kind=match|mismatch`;
- `/handover/print/tails` — «Печать листа хвостов».

`?auto=1` открывает окно печати сразу (`static/handover_print.js`). Кнопка «Печать» листа — та же
ссылка: страница собирается заново, поэтому «напечатано» и отметки подписей — на момент печати.
Право — раздела: служба ресепшена и менеджер; модуля у отеля нет — 404.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.staff_portal import handover_cash, handover_pages, handover_print, pages
from hospitality.staff_portal import queue as queue_page
from hospitality.staff_portal.handover_tails import member_names

router = APIRouter(tags=["staff-portal"])

_TEMPLATE = "handover_print.html"


async def _desk(request: Request) -> tuple[StaffContext, TenantConfig] | Response:
    result = await pages.page_context(request, pages.reception_role)
    if isinstance(result, Response):
        return result
    config = await queue_page.tenant_config(result)
    if config is None or not handover_pages.module_on(config):
        raise HTTPException(status_code=404)
    return result, config


async def _page(staff: StaffContext, title: str, **context: Any) -> Response:
    return await pages.hotel_page(
        staff, _TEMPLATE, tenant_name=staff.tenant_name, page_title=title, **context
    )


@router.get(
    "/{tenant_slug}/handover/print/blank", response_class=HTMLResponse, include_in_schema=False
)
async def handover_blank_print(
    request: Request,
    tenant_slug: str,
    kind: Annotated[handover_api.SheetKind, Query()] = handover_api.SheetKind.MATCH,
) -> Response:
    del tenant_slug
    desk = await _desk(request)
    if isinstance(desk, Response):
        return desk
    staff, config = desk
    base = f"/staff/{staff.tenant_slug}/handover"
    return await _page(
        staff,
        "Пустой бланк",
        sheet=handover_print.empty_sheet(config.shift_handover, kind, config.tzinfo, utc_now()),
        print_href=f"{base}/print/blank?kind={kind.value}&auto=1",
        back_href=base,
        choices=[
            {
                "label": label,
                "href": f"{base}/print/blank?kind={value.value}",
                "current": value is kind,
            }
            for value, label in handover_cash.KINDS
        ],
    )


@router.get(
    "/{tenant_slug}/handover/print/tails", response_class=HTMLResponse, include_in_schema=False
)
async def handover_tails_print(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    desk = await _desk(request)
    if isinstance(desk, Response):
        return desk
    staff, config = desk
    base = f"/staff/{staff.tenant_slug}/handover"
    board = await handover_api.tail_board(staff)
    return await _page(
        staff,
        "Лист хвостов",
        tails=handover_print.tails_sheet(
            board, trial=config.shift_handover.trial, zone=config.tzinfo, now=utc_now()
        ),
        print_href=f"{base}/print/tails?auto=1",
        back_href=f"{base}?tab=tails",
    )


@router.get(
    "/{tenant_slug}/handover/{handover_id:uuid}/print",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def handover_sheet_print(
    request: Request,
    tenant_slug: str,
    handover_id: uuid.UUID,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    del tenant_slug
    desk = await _desk(request)
    if isinstance(desk, Response):
        return desk
    staff, config = desk
    try:
        printed = await handover_api.print_handover(staff, handover_id, revision)
    except AppError as error:
        if error.code == handover_api.ERR_HANDOVER_NOT_FOUND:
            raise HTTPException(status_code=404) from error
        raise
    zone, now = config.tzinfo, utc_now()
    handover = printed.handover
    base = f"/staff/{staff.tenant_slug}/handover"
    href = f"{base}/{handover_id}/print"
    number = handover.revision.number
    sheet: dict[str, Any]
    if printed.corrects is not None:
        names = await member_names(staff)
        sheet = {"correction": handover_print.correction_sheet(printed, names, zone, now)}
    else:
        sheet = {"sheet": handover_print.filled_sheet(handover, zone, now)}
    return await _page(
        staff,
        f"{handover.shift_label}, {handover.shift_date:%d.%m.%Y}",
        **sheet,
        print_href=f"{href}?revision={number}&auto=1",
        back_href=f"{base}?date={handover.shift_date.isoformat()}&shift={handover.shift_key}",
        # Закрытую смену исправляли: подписанный бланк и каждое исправление — своим листом.
        choices=[
            {
                "label": f"Бланк · редакция {item}"
                if item == printed.printable[0]
                else f"Исправление · редакция {item}",
                "href": f"{href}?revision={item}",
                "current": item == number,
            }
            for item in printed.printable
        ]
        if len(printed.printable) > 1
        else [],
    )
