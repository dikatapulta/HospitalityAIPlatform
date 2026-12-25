"""Панель оператора: карточка отеля — чек-лист «До первого гостя» и лист QR (spec 0097 §6).

- `GET /operator/hotels/{hotel_code}` — пункты шага 6 рунбука по живым данным
  (`operator_checklist`), у каждого — кто делает и ссылка на шаг профиля, «Менеджер» или
  лист QR.
- `GET /operator/hotels/{hotel_code}/qr` — печатный лист: номер и QR постоянного адреса чата
  номера (`checkin.room_chat_url`) на каждый номер из конфига. Адрес не секрет: войти гость
  сможет только по коду заселения (ADR-008 §3).

Только чтение — форм и записи нет, поэтому и CSRF-щита нет. Неподключённый отель ведёт
в мастер, неизвестный код — 404. Роутер подключается после `operator_wizard`:
`/operator/hotels/new` — мастер, а не отель с кодом `new` (код зарезервирован).
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.platform import operator_auth, operator_hotels
from hospitality.platform.config import load_tenant_config
from hospitality.platform.operator_auth import OperatorContext
from hospitality.platform.operator_hotels import OperatorHotel
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.staff_portal import browser, checkin
from hospitality.staff_portal.arrival_slip_sheets import SLIPS_PER_SHEET
from hospitality.staff_portal.operator_checklist import (
    NO_STAFF,
    ChecklistItem,
    ChecklistLink,
    hotel_checklist,
)
from hospitality.staff_portal.operator_pages import (
    HOTELS_PATH,
    LOGIN_PATH,
    LOGOUT_PATH,
    NEW_HOTEL_PATH,
    PROGRESS,
    hotel_path,
    manager_path,
    profile_path,
    require_operator_panel_enabled,
    room_qr_path,
)
from hospitality.staff_portal.rendering import render_page

_OPERATOR: Final = "Делает оператор"
_MANAGER: Final = "Делает менеджер отеля в кабинете"

router = APIRouter(
    prefix="/operator",
    tags=["operator-panel"],
    dependencies=[Depends(require_operator_panel_enabled)],
)


@router.get("/hotels/{hotel_code}", response_class=HTMLResponse, summary="Отель: до первого гостя")
async def hotel_page(request: Request, hotel_code: str) -> Response:
    operator = await _operator(request)
    if operator is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    hotel = await _connected_hotel(hotel_code)
    if isinstance(hotel, Response):
        return hotel
    checklist = await hotel_checklist(hotel)
    return browser.html_page(
        render_page(
            "operator_hotel.html",
            hotel=hotel,
            connected=hotel.connected_on.strftime("%d.%m.%Y") if hotel.connected_on else "",
            progress=PROGRESS.format(done=checklist.done_count, total=len(checklist.items)),
            items=[_item_view(item, hotel.slug) for item in checklist.items],
            no_staff=NO_STAFF,
            profile_href=profile_path(hotel.slug),
            hotels_path=HOTELS_PATH,
            display_name=operator.display_name,
            logout_action=LOGOUT_PATH,
        )
    )


@router.get("/hotels/{hotel_code}/qr", response_class=HTMLResponse, summary="Отель: лист QR")
async def room_qr_page(request: Request, hotel_code: str) -> Response:
    """QR рисуются в потоке, как листки по броням: 150 номеров — около полусекунды счёта."""
    operator = await _operator(request)
    if operator is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    hotel = await _connected_hotel(hotel_code)
    if isinstance(hotel, Response):
        return hotel
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, hotel.tenant_id)
    rooms = [room.number for room in config.hotel_rooms]
    cards = await asyncio.to_thread(_cards, hotel.slug, rooms)
    return browser.html_page(
        render_page(
            "operator_room_qr.html",
            hotel=hotel,
            count=len(cards),
            sheets=[
                cards[start : start + SLIPS_PER_SHEET]
                for start in range(0, len(cards), SLIPS_PER_SHEET)
            ],
            hotel_href=hotel_path(hotel.slug),
            rooms_href=f"{profile_path(hotel.slug)}?step=3",
            display_name=operator.display_name,
            logout_action=LOGOUT_PATH,
        )
    )


def _cards(slug: str, rooms: list[str]) -> list[dict[str, str]]:
    return [
        {"room": room, "qr_svg": checkin.qr_svg(checkin.room_chat_url(slug, room))}
        for room in rooms
    ]


def _item_view(item: ChecklistItem, slug: str) -> dict[str, Any]:
    href = ""
    if item.link is ChecklistLink.PROFILE:
        href = f"{profile_path(slug)}?step={item.step}" if item.step else profile_path(slug)
    elif item.link is ChecklistLink.MANAGER:
        href = manager_path(slug)
    elif item.link is ChecklistLink.ROOM_QR:
        href = room_qr_path(slug)
    return {
        "title": item.title,
        "done": item.done,
        "detail": item.detail,
        "who": _MANAGER if item.by_manager else _OPERATOR,
        "href": href,
        "link_text": item.link_text,
        "services": item.services,
    }


async def _operator(request: Request) -> OperatorContext | None:
    try:
        return await operator_auth.require_operator(request)
    except AppError:
        return None


async def _connected_hotel(slug: str) -> OperatorHotel | Response:
    """Подключённый отель; нет такого — 404; подключение не завершено — в мастер."""
    hotel = await operator_hotels.hotel_by_code(slug)
    if hotel is None:
        raise HTTPException(status_code=404)
    if hotel.connected_on is None:
        return RedirectResponse(f"{NEW_HOTEL_PATH}?code={hotel.slug}", status_code=303)
    return hotel
