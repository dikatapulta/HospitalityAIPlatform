"""Панель оператора: шаг 5 мастера «Менеджер» (spec 0097 §4 п. 5).

- `GET /operator/hotels/{hotel_code}/manager` — шаг 5 подключённого отеля; `?connected=1` —
  плашка «подключён» сразу после мастера.
- `POST /operator/hotels/{hotel_code}/manager` — «Пригласить»: имя и логин →
  `operator_manager.invite_first_manager`; ссылка — в ответе, один раз.
- `POST /operator/hotels/{hotel_code}/manager/reissue` — «Новая ссылка» у ждущего или
  недавно истёкшего приглашения менеджера.

Шаг открыт, пока у отеля нет активного менеджера; есть — только текст, что сотрудников
приглашает он. Своя форма, не кнопка шагов 1–4: шаги 1–4 пишут конфиг, шаг 5 — приглашение.
CSRF-щит каждой формы — `browser.is_cross_origin` до чтения формы (канон `superadmin.py`).
«Поделиться» и «Скопировать» — `operator_invite.js`; без него ссылку копируют из поля.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.platform import operator_auth, operator_hotels, operator_manager
from hospitality.platform.operator_auth import OperatorContext
from hospitality.platform.operator_hotels import OperatorHotel
from hospitality.platform.operator_manager import ERR_AUTH_HOTEL_HAS_MANAGER
from hospitality.platform.staff_credentials import ERR_AUTH_LOGIN_INVALID
from hospitality.platform.staff_invite_limit import ERR_AUTH_INVITE_RATE_LIMITED
from hospitality.platform.staff_invites import (
    ERR_AUTH_INVITE_INVALID,
    ERR_AUTH_MANAGER_INVITES_PENDING,
    StaffInviteGrant,
)
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import browser
from hospitality.staff_portal.operator_form import MANAGER_STEP, STEPS
from hospitality.staff_portal.operator_pages import (
    CONNECTED_NOTICE,
    HOTELS_PATH,
    LOGIN_PATH,
    LOGOUT_PATH,
    NEW_HOTEL_PATH,
    manager_path,
    profile_path,
    require_operator_panel_enabled,
)
from hospitality.staff_portal.rendering import render_page
from hospitality.staff_portal.team import invite_url

logger = get_logger(module=__name__)

# Предел — колонка `staff_invites.invited_name`.
_MAX_NAME: Final = 255

# Тексты — founder-review 2026-12-16-pr1194-operator-panel («Менеджер»).
_NAME_EMPTY: Final = "Впишите имя менеджера."
_NAME_LONG: Final = f"Имя — не длиннее {_MAX_NAME} знаков."
_LOGIN_FORMAT: Final = "Логин — латинские буквы и цифры, от 3 до 12 знаков, первой — буква."
_LOGIN_TAKEN: Final = "Логин {login} уже занят в отеле — выберите другой."
_REISSUE_LOGIN_TAKEN: Final = (
    "Логин {login} уже занят в отеле — пригласите менеджера заново с другим логином."
)
_FORM_ERRORS: Final = {
    ERR_AUTH_INVITE_RATE_LIMITED: "Слишком много ссылок за сутки — продолжите завтра.",
    ERR_AUTH_MANAGER_INVITES_PENDING: (
        "Слишком много неотвеченных приглашений менеджера — выдайте новую ссылку одному "
        "из них ниже."
    ),
    ERR_AUTH_INVITE_INVALID: "Приглашение уже недействительно — обновите страницу.",
}
_FAILED: Final = "Приглашение не выпущено — попробуйте ещё раз."

router = APIRouter(
    prefix="/operator",
    tags=["operator-panel"],
    dependencies=[Depends(require_operator_panel_enabled)],
)


@router.get("/hotels/{hotel_code}/manager", response_class=HTMLResponse, summary="Мастер: менеджер")
async def manager_page(request: Request, hotel_code: str, connected: str = "") -> Response:
    operator = await _operator(request)
    if operator is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    hotel = await _connected_hotel(hotel_code)
    if isinstance(hotel, Response):
        return hotel
    notice = CONNECTED_NOTICE.format(name=hotel.name) if connected else None
    return await _page(hotel, operator=operator, notice=notice)


@router.post(
    "/hotels/{hotel_code}/manager", response_class=HTMLResponse, summary="Мастер: пригласить"
)
async def invite_manager(
    request: Request,
    hotel_code: str,
    invited_name: Annotated[str, Form()] = "",
    login: Annotated[str, Form()] = "",
) -> Response:
    """Дефолты пустые — урезанный POST получает форму с текстом, а не JSON-конверт 422."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    operator = await _operator(request)
    if operator is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    hotel = await _connected_hotel(hotel_code)
    if isinstance(hotel, Response):
        return hotel
    name, login = " ".join(invited_name.split()), login.strip()
    values = {"invited_name": name, "login": login}
    problem = _NAME_EMPTY if not name else _NAME_LONG if len(name) > _MAX_NAME else None
    if problem is not None:
        errors = {"invited_name": problem}
        return await _page(hotel, operator=operator, values=values, errors=errors, status=422)
    try:
        grant = await operator_manager.invite_first_manager(
            hotel.tenant_id, name, login, operator_user_id=operator.user_id
        )
    except AppError as refused:
        errors = _errors(refused, login=login.upper(), field="login", taken=_LOGIN_TAKEN)
        return await _refused(hotel, operator, refused, values=values, errors=errors)
    return await _page(hotel, operator=operator, grant=grant)


@router.post(
    "/hotels/{hotel_code}/manager/reissue",
    response_class=HTMLResponse,
    summary="Мастер: новая ссылка менеджеру",
)
async def reissue_manager_invite(
    request: Request,
    hotel_code: str,
    invite_id: Annotated[str, Form()] = "",
    login: Annotated[str, Form()] = "",
) -> Response:
    """Прежняя ссылка гаснет; имя и логин те же, срок заново. `login` — только для текста
    отказа «логин уже занят»: выпуск берёт логин из самого приглашения."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    operator = await _operator(request)
    if operator is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    hotel = await _connected_hotel(hotel_code)
    if isinstance(hotel, Response):
        return hotel
    try:
        grant = await operator_manager.reissue_manager_invite(
            hotel.tenant_id, _invite_id(invite_id), operator_user_id=operator.user_id
        )
    except AppError as refused:
        errors = _errors(refused, login=login, field="form", taken=_REISSUE_LOGIN_TAKEN)
        return await _refused(hotel, operator, refused, errors=errors)
    return await _page(hotel, operator=operator, grant=grant)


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


def _invite_id(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        # Не номер приглашения — то же, что чужое: один ответ ERR-AUTH-004.
        raise AppError(
            code=ERR_AUTH_INVITE_INVALID, message="Unknown invite", status_code=410
        ) from None


def _errors(refused: AppError, *, login: str, field: str, taken: str) -> dict[str, str]:
    """Отказ выпуска — текст у поля или над формой; «есть менеджер» — без текста:
    страница сама покажет закрытый шаг."""
    if refused.code == ERR_AUTH_HOTEL_HAS_MANAGER:
        return {}
    if refused.code == ERR_AUTH_LOGIN_INVALID:
        text = taken.format(login=login) if refused.status_code == 409 else _LOGIN_FORMAT
        return {field: text}
    return {"form": _FORM_ERRORS.get(refused.code, _FAILED)}


async def _refused(
    hotel: OperatorHotel,
    operator: OperatorContext,
    refused: AppError,
    *,
    errors: dict[str, str],
    values: dict[str, str] | None = None,
) -> Response:
    logger.info(
        "operator.manager_invite_rejected",
        error_code=refused.code,
        tenant_id=str(hotel.tenant_id),
        operator_user_id=str(operator.user_id),
    )
    return await _page(
        hotel, operator=operator, values=values, errors=errors, status=refused.status_code
    )


async def _page(
    hotel: OperatorHotel,
    *,
    operator: OperatorContext,
    notice: str | None = None,
    grant: StaffInviteGrant | None = None,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    status: int | None = None,
) -> Response:
    has_manager = await operator_manager.has_active_manager(hotel.tenant_id)
    invites = [] if has_manager else await operator_manager.manager_invites(hotel.tenant_id)
    steps = [
        (number, label, f"{profile_path(hotel.slug)}?step={number}")
        for number, label in enumerate(STEPS, start=1)
    ]
    return browser.html_page(
        render_page(
            "operator_manager.html",
            hotel=hotel,
            steps=steps,
            manager_step=(len(STEPS) + 1, MANAGER_STEP),
            notice=notice,
            has_manager=has_manager,
            invites=invites,
            grant=grant,
            grant_url=invite_url(grant.invite_token) if grant is not None else "",
            invite_ttl_hours=get_settings().staff_invite_ttl_hours,
            values=values or {},
            errors=errors or {},
            action=manager_path(hotel.slug),
            reissue_action=f"{manager_path(hotel.slug)}/reissue",
            hotels_path=HOTELS_PATH,
            display_name=operator.display_name,
            logout_action=LOGOUT_PATH,
        ),
        status_code=status or (422 if errors else 200),
    )
