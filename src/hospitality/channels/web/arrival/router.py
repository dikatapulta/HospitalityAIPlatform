"""Маршруты ссылки заезда: номер комнаты → гостевая сессия (spec 0101 §4) и анкета до
заезда (spec 0104 §3) — только приём, ответов гостя ни один маршрут не отдаёт.

Саму страницу отдаёт `GET /w/{slug}/b/{token}` (`channels/web/router.py`): адрес у ссылки
заезда и ссылки с листка один. Анонимно по токену, под лимитами по адресу и по ссылке
(ADR-008 §6); cookie — тем же контрактом, что у ввода кода.
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Request, Response, status

from hospitality.channels.web import service
from hospitality.channels.web.arrival import entry
from hospitality.channels.web.arrival.form import SUBMIT_PATH
from hospitality.channels.web.arrival.page import ENTRY_PATH
from hospitality.channels.web.router import (
    SESSION_COOKIE,
    BindToken,
    _set_session_cookie,
    bind_router,
)
from hospitality.channels.web.schemas import ArrivalRoomBody, BindSessionResult
from hospitality.modules.prearrival.api import PrearrivalAnswers
from hospitality.shared.clientip import client_ip
from hospitality.shared.errors import ErrorResponse
from hospitality.shared.tenancy import tenant_context

router = APIRouter(prefix=bind_router.prefix, tags=["web-chat"])


@router.post(
    "/{tenant_slug}/b/{token}" + ENTRY_PATH,
    summary="Вход по ссылке заезда: согласие и номер комнаты → гостевая сессия",
    responses={
        401: {
            "model": ErrorResponse,
            "description": "Номер не прислан, а живой сессии нет (ERR-WEB-002)",
        },
        403: {
            "model": ErrorResponse,
            "description": "Номер не совпал, ссылка заперта или погашена (ERR-WEB-008)",
        },
        404: {
            "model": ErrorResponse,
            "description": "Неизвестный отель (ERR-WEB-001) или ссылки заезда выключены"
            " (ERR-PREARRIVAL-003)",
        },
        409: {
            "model": ErrorResponse,
            "description": "До дня заезда или заселения ещё не видно (ERR-WEB-008)",
        },
        422: {
            "model": ErrorResponse,
            "description": "Тело не JSON, номер длиннее 20 или токен длиннее 128 символов"
            " (ERR-PLATFORM-002)",
        },
        429: {
            "model": ErrorResponse,
            "description": "Лимит по адресу, по ссылке или по комнате (ERR-WEB-005)",
        },
    },
)
async def arrival_session(
    tenant_slug: str,
    token: BindToken,
    body: ArrivalRoomBody,
    request: Request,
    response: Response,
    guest_session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> BindSessionResult:
    """Нажатие кнопки-согласия на странице ссылки заезда. JSON-тело — щит от
    кросс-доменной формы, как у `BindSessionBody` (#160)."""
    tenant_id, hotel_name = await service.resolve_hotel(tenant_slug)
    with tenant_context(tenant_id):
        grant = await entry.start_session_from_arrival_link(
            token,
            body.room_number,
            hotel_name=hotel_name,
            client_ip=client_ip(request),
            current_session_token=guest_session,
        )
        session = await service.resolve_session(grant.session_token)
        if session is None:
            # Гонка: Stay погашен между привязкой и чтением (канон start_session).
            raise await service.unauthenticated_error()
    _set_session_cookie(response, tenant_slug, grant.session_token, session.check_out_at)
    return BindSessionResult(
        room_number=grant.room_number,
        chat_url=f"/g/{tenant_slug}/{quote(grant.room_number, safe='')}",
    )


@router.post(
    "/{tenant_slug}/b/{token}" + SUBMIT_PATH,
    summary="Анкета до заезда: согласие и ответы гостя",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        403: {
            "model": ErrorResponse,
            "description": "Ссылка заперта или погашена (ERR-WEB-008)",
        },
        404: {
            "model": ErrorResponse,
            "description": "Неизвестный отель (ERR-WEB-001), ссылки заезда или анкета выключены"
            " (ERR-PREARRIVAL-003, ERR-PREARRIVAL-010)",
        },
        409: {
            "model": ErrorResponse,
            "description": "День заезда наступил или отель сменил анкету (ERR-WEB-008)",
        },
        422: {
            "model": ErrorResponse,
            "description": "Тело не JSON, поле вне перечня или не того вида (ERR-PLATFORM-002)",
        },
        429: {
            "model": ErrorResponse,
            "description": "Лимит по адресу или по ссылке (ERR-WEB-005)",
        },
        503: {
            "model": ErrorResponse,
            "description": "Ключа шифрования нет — ответы не записаны (ERR-FILES-005)",
        },
    },
)
async def arrival_form(
    tenant_slug: str, token: BindToken, answers: PrearrivalAnswers, request: Request
) -> None:
    """Кнопка «Отправить» — она же согласие. Ответа с телом нет: сохранённого не показываем.
    JSON-тело — щит от кросс-доменной формы, как у номера комнаты (#160)."""
    tenant_id = await service.resolve_tenant(tenant_slug)
    with tenant_context(tenant_id):
        await entry.accept_form(token, answers, client_ip=client_ip(request))
