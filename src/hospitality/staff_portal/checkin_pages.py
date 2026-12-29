"""Страница раздела «Заселение» (`readme/checkin.md`): поиск комнаты и форма
«Заселить» (spec 0033 §6, PR E); листки по броням (spec 0101 §5); карточка анкеты до
заезда (spec 0104 §5).

Канон авторизации и рендера — `pages.py`; действия карточки Stay — `stay_api.py`.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_staff_checkin
from hospitality.staff_portal import (
    arrival_slip_sheets,
    arrival_slips,
    browser,
    checkin,
    pages,
    prearrival_forms,
)

logger = get_logger(module=__name__)

router = APIRouter(tags=["staff-portal"])


@router.get(
    "/{tenant_slug}/checkin",
    response_class=HTMLResponse,
    summary="Страница заселения (spec 0033 §6)",
)
async def checkin_page(request: Request, tenant_slug: str) -> Response:
    """Форма «комната → ночи → гости → Заселить»; `?room=` открывает карточку
    занятой комнаты (или ту же форму с подсказкой «свободна»); `?day=` — день
    блока «Заселены за день» (#832)."""
    del tenant_slug
    result = await pages.page_context(request, pages.reception_role)
    if isinstance(result, Response):
        return result
    context = await checkin.build_checkin_context(
        result, request.query_params.get("room"), day_query=request.query_params.get("day")
    )
    return await pages.hotel_page(result, "checkin.html", **context)


@router.post(
    "/{tenant_slug}/checkin",
    response_class=HTMLResponse,
    summary="Заселить: Guest + Stay + код + QR ссылки привязки",
)
async def checkin_submit(
    request: Request,
    tenant_slug: str,
    room: Annotated[str, Form()] = "",
    nights: Annotated[str, Form()] = "1",
    nights_custom: Annotated[str, Form()] = "",
    guests: Annotated[str, Form()] = "1",
    guests_custom: Annotated[str, Form()] = "",
) -> Response:
    """HTML-форма (канон CSRF — как логин: Origin-проверка + SameSite). Успех
    рендерится СРАЗУ, без redirect: код заселения показывается ровно один раз.
    Повторный submit той же комнаты (refresh) — не дубль, а карточка занятой
    комнаты (ERR-GUESTS-002 держит БД). Дефолты полей — как у логина: урезанный
    POST получает HTML-форму, а не 422-конверт."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    del tenant_slug
    result = await pages.page_context(request, pages.reception_role)
    if isinstance(result, Response):
        return result
    try:
        form = checkin.parse_checkin_form(room, nights, nights_custom, guests, guests_custom)
    except checkin.CheckinFormError as error:
        context = await checkin.build_checkin_context(result, None)
        context["error"] = str(error)
        context["error_field"] = error.field
        context["room_query"] = room.strip()
        # Введённое возвращается в форму: ошибка под одним полем не стирает остальные.
        context["form_values"] = {
            "nights": nights,
            "nights_custom": nights_custom.strip(),
            "guests": guests,
            "guests_custom": guests_custom.strip(),
        }
        return await pages.hotel_page(result, "checkin.html", status_code=422, **context)
    timing = await checkin.hotel_timing(result)
    try:
        checked = await guests_api.check_in(
            guests_api.StayCheckIn(
                room_number=form.room_number,
                check_out_at=checkin.checkout_at_utc(timing, form.nights, now=utc_now()),
                guests_count=form.guests_count,
            ),
            acting_user=result.actor(),
        )
    except AppError as error:
        if error.code != guests_api.ERR_GUESTS_ROOM_OCCUPIED:
            raise
        context = await checkin.build_checkin_context(
            result, form.room_number, flash="Комната уже заселена — вот её карточка."
        )
        return await pages.hotel_page(result, "checkin.html", status_code=409, **context)
    bind_token = await guests_api.issue_bind_link(checked.stay.id)
    logger.info(
        "staff.stay_checked_in",
        stay_id=str(checked.stay.id),
        room_number=checked.stay.room_number,
        guests_count=checked.stay.guests_count,
        user_id=str(result.user_id),
    )
    record_staff_checkin()
    context = await checkin.build_checkin_context(result, None)
    context["card"] = await checkin.stay_card(
        result,
        checked.stay,
        timing.zone,
        access_code=checked.access_code,
        bind_token=bind_token,
        timing=timing,
    )
    return await pages.hotel_page(result, "checkin.html", **context)


@router.post(
    "/{tenant_slug}/checkin/slips",
    response_class=HTMLResponse,
    summary="Листки по броням на сегодня — пачкой (spec 0101 §5)",
)
async def print_day_slips(request: Request, tenant_slug: str) -> Response:
    """Выпустить бумажные ссылки заездам дня без листка и показать листки к печати.
    Повторная отправка (refresh) печатает только новые брони; ссылки заезда у отеля
    выключены — 404 ERR-PREARRIVAL-003."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    del tenant_slug
    result = await pages.page_context(request, pages.reception_role)
    if isinstance(result, Response):
        return result
    slips = await prearrival_api.issue_day_slips()
    logger.info("staff.arrival_slips_printed", count=len(slips), user_id=str(result.user_id))
    if not slips:
        context = await checkin.build_checkin_context(
            result, None, flash=arrival_slips.NOTHING_TO_PRINT
        )
        return await pages.hotel_page(result, "checkin.html", **context)
    return await _slips_page(result, slips)


@router.post(
    "/{tenant_slug}/checkin/slip",
    response_class=HTMLResponse,
    summary="Листок по брони: поиск по номеру и печать (spec 0101 §5)",
)
async def print_booking_slip(
    request: Request,
    tenant_slug: str,
    booking: Annotated[str, Form(max_length=64)] = "",
    invite_id: Annotated[uuid.UUID | None, Form()] = None,
) -> Response:
    """Одна бронь — сразу листок; несколько совпадений — выбор с датой заезда, без печати
    наугад. Прежний бумажный листок этой брони гаснет, ссылка из письма — нет."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    del tenant_slug
    result = await pages.page_context(request, pages.reception_role)
    if isinstance(result, Response):
        return result
    if invite_id is None:
        matches = await prearrival_api.find_arrival_invites(booking)
        if len(matches) != 1:
            error = None
            if not matches:
                blank = not booking.strip()
                error = arrival_slips.EMPTY_BOOKING if blank else arrival_slips.BOOKING_NOT_FOUND
            return await _slip_search_page(result, booking, error=error, matches=matches)
        invite_id = matches[0].id
    try:
        slip = await prearrival_api.issue_slip(invite_id)
    except AppError as error:
        if error.code != prearrival_api.ERR_PREARRIVAL_INVITE_NOT_FOUND:
            raise
        # Бронь отменили, пока ресепшен выбирал строку.
        return await _slip_search_page(result, booking, error=arrival_slips.BOOKING_NOT_FOUND)
    logger.info("staff.arrival_slip_printed", invite_id=str(invite_id), user_id=str(result.user_id))
    return await _slips_page(result, [slip])


@router.get(
    "/{tenant_slug}/checkin/forms/{invite_id}",
    response_class=HTMLResponse,
    summary="Карточка анкеты до заезда — службе ресепшена (spec 0104 §5)",
)
async def prearrival_form_page(
    request: Request, tenant_slug: str, invite_id: uuid.UUID
) -> Response:
    """Ответы без данных документа: их отдаёт «Показать данные» (`prearrival_forms_api.py`).
    Менеджеру без службы ресепшена — 404; анкета у отеля выключена — 404 ERR-PREARRIVAL-010;
    ответов уже нет — страница «Заселение» с этой фразой."""
    del tenant_slug
    result = await pages.page_context(request, pages.reception_role)
    if isinstance(result, Response):
        return result
    if not prearrival_forms.can_open(result):
        raise HTTPException(status_code=404)
    try:
        form = await prearrival_api.read_submitted_form(invite_id)
    except AppError as error:
        if error.code != prearrival_api.ERR_PREARRIVAL_FORM_CLOSED:
            raise
        context = await checkin.build_checkin_context(result, None, flash=prearrival_forms.CLOSED)
        return await pages.hotel_page(result, "checkin.html", **context)
    context = prearrival_forms.card_context(result, form, await checkin.hotel_zone(result))
    return await pages.hotel_page(result, "prearrival_form.html", **context)


async def _slips_page(staff: StaffContext, slips: list[prearrival_api.ArrivalSlip]) -> Response:
    return await pages.hotel_page(
        staff,
        "arrival_slips.html",
        display_name=staff.display_name,
        tenant_name=staff.tenant_name,
        tenant_slug=staff.tenant_slug,
        **await arrival_slip_sheets.sheets_context(slips, tenant_slug=staff.tenant_slug),
    )


async def _slip_search_page(
    staff: StaffContext,
    booking: str,
    *,
    error: str | None,
    matches: list[prearrival_api.ArrivalInviteRead] | None = None,
) -> Response:
    """Та же страница «Заселение» с ошибкой под полем поиска или с выбором брони."""
    context = await checkin.build_checkin_context(staff, None)
    context["slips"] = await arrival_slips.panel_context(
        booking=booking.strip(), error=error, matches=matches or ()
    )
    return await pages.hotel_page(
        staff, "checkin.html", status_code=422 if error else 200, **context
    )
