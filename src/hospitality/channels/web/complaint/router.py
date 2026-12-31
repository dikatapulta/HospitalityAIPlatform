"""Маршруты жалобы без кода заселения: `/c/{отель}/{место}` (spec 0119 §6, ADR-039).

Анонимная дверь только на запись — явное решение (FOUNDATION §11): cookie и сессии нет, страница
и ответ ничего о гостях отеля не говорят. Контекст тенанта маршрут ставит сам по slug, как
веб-чат (ADR-008 §6). Место — комната из списка отеля или ключ `complaints.places`; чужое место и
выключенная форма — один и тот же 404.
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Path, Request
from fastapi.responses import HTMLResponse

from hospitality.channels.web import look, service
from hospitality.channels.web.complaint import form, hotel, page
from hospitality.modules.feedback import api as feedback_api
from hospitality.shared.errors import AppError, ErrorResponse
from hospitality.shared.tenancy import tenant_context

router = APIRouter(prefix=hotel.PREFIX, tags=["complaint-form"])

# Ключ места — до 32 символов, номер комнаты — до 20.
PlacePath = Annotated[str, Path(max_length=32)]
_UNKNOWN: Final = "Неизвестный отель (ERR-WEB-001)"


@router.get(
    "/{tenant_slug}/{place}",
    response_class=HTMLResponse,
    summary="Форма жалобы без кода заселения (содержимое QR в лифте, ресторане)",
    responses={404: {"description": f"{_UNKNOWN}; форма выключена или места нет — страница"}},
)
async def complaint_page(request: Request, tenant_slug: str, place: PlacePath) -> HTMLResponse:
    tenant_id, hotel_name = await service.resolve_hotel(tenant_slug)
    with tenant_context(tenant_id):
        config = await hotel.hotel_config()
        chat_look = await look.hotel_look()
    logo_url = look.logo_url(tenant_slug, chat_look)
    opened = hotel.open_form(config, place)
    if opened is None:
        phone = config.reception_phone if config is not None else None
        return HTMLResponse(
            page.render_closed(phone, hotel_name=hotel_name, look=chat_look, logo_url=logo_url),
            status_code=404,
            headers=page.HEADERS,
        )
    return HTMLResponse(
        page.render(
            opened,
            language=page.pick_language(request.headers.get("accept-language")),
            hotel_name=hotel_name,
            tenant_slug=tenant_slug,
            look=chat_look,
            logo_url=logo_url,
            photos=hotel.form_photos_on(),
        ),
        headers=page.HEADERS,
    )


@router.post(
    "/{tenant_slug}/{place}",
    summary="Отправить жалобу; повтор ключа — та же жалоба",
    responses={
        404: {
            "model": ErrorResponse,
            "description": f"{_UNKNOWN}; форма выключена или места нет (ERR-COMPLAINT-001)",
        },
        413: {"model": ErrorResponse, "description": "Фото больше 5 МБ (ERR-FILES-001)"},
        415: {"model": ErrorResponse, "description": "Не фото (ERR-FILES-002)"},
        422: {"model": ErrorResponse, "description": "Форма вне правил (ERR-COMPLAINT-004)"},
        429: {
            "model": ErrorResponse,
            "description": "Лимит устройства, адреса или отеля (ERR-COMPLAINT-005)",
        },
        503: {
            "model": ErrorResponse,
            "description": "Дело записано, а людей не позвали (ERR-COMPLAINT-006); занято, не"
            " записано (ERR-COMPLAINT-007, ERR-FEEDBACK-006); хранилище фото недоступно"
            " (ERR-FILES-005, -006)",
        },
    },
)
async def send_complaint(
    request: Request, tenant_slug: str, place: PlacePath
) -> form.ComplaintAccepted:
    tenant_id = await service.resolve_tenant(tenant_slug)
    with tenant_context(tenant_id):
        opened = hotel.open_form(await hotel.hotel_config(), place)
        if opened is None:
            raise AppError(
                code=feedback_api.ERR_COMPLAINT_DISABLED,
                message="No complaint form at this address",
                status_code=404,
            )
        return await form.accept(opened, request)
