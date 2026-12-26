"""Панель оператора платформы `/operator/…` (spec 0097 §2, §3, §7).

Вне кабинета отеля: свой префикс, своя cookie `operator_session` (`path=/operator`),
тенанта у запросов нет — в цепочку `TenantResolver` сессия оператора не входит (ADR-008
§6, ревизия 16.12.2026). Выключатель `ENABLE_OPERATOR_PANEL` выключен — каждая операция
отвечает 404 раньше всех проверок, как будто маршрута нет.

- `GET/POST /operator/login` — дверь: логин, пароль, код; любой отказ — один текст.
- `POST /operator/logout` — выход; сессия кабинета отеля в том же браузере живёт.
- `GET /operator` — «Отели» (§3) с колонкой «До первого гостя»; без живой сессии
  оператора — переход на вход. Мастер «Подключить отель» и правка профиля —
  `operator_wizard.py` (§4), чек-лист отеля и лист QR — `operator_hotel_page.py` (§6).

CSRF-щит каждой формы — `browser.is_cross_origin` до чтения формы и до записи (канон
`superadmin.py`); страницы — через `browser.html_page` (`PAGE_HEADERS`).
"""

from __future__ import annotations

from typing import Annotated, Final
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.platform import operator_auth, operator_hotels
from hospitality.platform.operator_auth import OPERATOR_COOKIE_PATH, OPERATOR_SESSION_COOKIE
from hospitality.platform.staff_auth import ERR_AUTH_INVALID_CREDENTIALS
from hospitality.platform.staff_credentials import ERR_AUTH_LOGIN_RATE_LIMITED
from hospitality.shared.clientip import client_ip
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.staff_portal import browser
from hospitality.staff_portal.operator_checklist import checklist_progress
from hospitality.staff_portal.rendering import render_page

LOGIN_PATH: Final = "/operator/login"
LOGOUT_PATH: Final = "/operator/logout"
HOTELS_PATH: Final = "/operator"
NEW_HOTEL_PATH: Final = "/operator/hotels/new"


def hotel_path(slug: str) -> str:
    """Карточка подключённого отеля — чек-лист «До первого гостя» (§6)."""
    return f"/operator/hotels/{slug}"


def room_qr_path(slug: str) -> str:
    """Лист QR на все номера отеля (§6, пункт «QR в номерах»)."""
    return f"{hotel_path(slug)}/qr"


def profile_path(slug: str) -> str:
    """Профиль подключённого отеля в панели (§4)."""
    return f"{hotel_path(slug)}/profile"


def manager_path(slug: str) -> str:
    """Шаг 5 мастера «Менеджер» подключённого отеля (§4 п. 5)."""
    return f"{hotel_path(slug)}/manager"


# Надписи — founder-review 2026-12-16-pr1194-operator-panel («Вход»).
_REJECTED: Final = "Неверный логин, пароль или код."
_EMPTY: Final = "Введите логин, пароль и код."
# Знакомого устройства у двери оператора нет — подсказки кабинета о нём здесь неверны.
_RATE_LIMITED: Final = "Слишком много неудачных попыток входа. Подождите несколько минут."
_NOT_CONNECTED: Final = "Подключение не завершено"
PROGRESS: Final = "Готово {done} из {total}"
# Строка над карточкой входа: оператор — не сотрудник отеля, «Кабинет персонала» каркаса
# `_auth.html` ему неверен.
_BRAND: Final = "Necturn"
# Плашки после мастера и правки профиля — founder-review 2026-12-16-pr1194 («Отказы мастера»):
# подключённый отель мастер ведёт на шаг 5 «Менеджер», сохранённый профиль — в «Отели».
CONNECTED_NOTICE: Final = "Отель «{name}» подключён."
_SAVED_NOTICE: Final = "Профиль отеля «{name}» сохранён."


def require_operator_panel_enabled() -> None:
    """Панель выключена — маршрута как будто нет (spec 0097 §7)."""
    if not get_settings().enable_operator_panel:
        raise HTTPException(status_code=404)


router = APIRouter(
    prefix="/operator",
    tags=["operator-panel"],
    dependencies=[Depends(require_operator_panel_enabled)],
)


def _set_session_cookie(response: Response, token: str) -> None:
    """Cookie сессии оператора: срок — как у сессии (60 мин); срок и отзыв всё равно
    проверяет сервер на каждом запросе (`operator_auth.resolve_operator`)."""
    response.set_cookie(
        OPERATOR_SESSION_COOKIE,
        token,
        max_age=get_settings().staff_superadmin_session_ttl_minutes * 60,
        path=OPERATOR_COOKIE_PATH,
        httponly=True,
        secure=True,
        samesite="lax",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        OPERATOR_SESSION_COOKIE,
        path=OPERATOR_COOKIE_PATH,
        httponly=True,
        secure=True,
        samesite="lax",
    )


def _login_form(
    *, operator_login: str = "", error: str | None = None, status: int = 200
) -> Response:
    return browser.html_page(
        render_page(
            "operator_login.html",
            action=LOGIN_PATH,
            operator_login=operator_login,
            error=error,
            auth_brand=_BRAND,
        ),
        status_code=status,
    )


@router.get("/login", response_class=HTMLResponse, summary="Вход оператора: форма")
async def operator_login_page(request: Request) -> Response:
    """Живая сессия оператора — сразу «Отели»; иначе форма."""
    token = request.cookies.get(OPERATOR_SESSION_COOKIE, "")
    if await operator_auth.resolve_operator(token) is not None:
        return RedirectResponse(HOTELS_PATH, status_code=303)
    return _login_form()


@router.post("/login", response_class=HTMLResponse, summary="Вход оператора: логин + пароль + код")
async def operator_login_submit(
    request: Request,
    login: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    code: Annotated[str, Form()] = "",
) -> Response:
    """Успех → cookie, прежняя сессия оператора этого браузера погашена, 303 на «Отели»;
    отказ → та же форма с текстом. Дефолты пустые — урезанный POST получает форму, а не
    JSON-конверт 422 (канон `login.py`)."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    if not login.strip() or not password or not code.strip():
        return _login_form(operator_login=login.strip(), error=_EMPTY, status=422)
    try:
        grant = await operator_auth.operator_login(
            login, password, code, client_ip=client_ip(request)
        )
    except AppError as rejected:
        if rejected.code == ERR_AUTH_INVALID_CREDENTIALS:
            error = _REJECTED
        elif rejected.code == ERR_AUTH_LOGIN_RATE_LIMITED:
            error = _RATE_LIMITED
        else:
            error = browser.AUTH_ERROR_MESSAGES.get(rejected.code, _REJECTED)
        return _login_form(operator_login=login.strip(), error=error, status=rejected.status_code)
    await operator_auth.operator_logout(request.cookies.get(OPERATOR_SESSION_COOKIE, ""))
    response: Response = RedirectResponse(HOTELS_PATH, status_code=303)
    _set_session_cookie(response, grant.session_token)
    return response


@router.post("/logout", summary="Выход оператора")
async def operator_logout_submit(request: Request) -> Response:
    """Гасит сессию оператора и cookie; сессию кабинета отеля не трогает."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    await operator_auth.operator_logout(request.cookies.get(OPERATOR_SESSION_COOKIE, ""))
    response: Response = RedirectResponse(LOGIN_PATH, status_code=303)
    _clear_session_cookie(response)
    return response


@router.get("", response_class=HTMLResponse, summary="Панель оператора: отели")
async def hotels_page(request: Request, saved: str = "") -> Response:
    """Все отели платформы (§3); без живой сессии оператора — 303 на вход.

    `saved` — код отеля после правки профиля: плашка с его названием (кода, которого
    в списке нет, плашка не показывает)."""
    try:
        operator = await operator_auth.require_operator(request)
    except AppError:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    hotels = await operator_hotels.list_hotels()
    names = {hotel.slug: hotel.name for hotel in hotels}
    notice = _SAVED_NOTICE.format(name=names[saved]) if saved in names else None
    rows = [await _hotel_row(hotel) for hotel in hotels]
    return browser.html_page(
        render_page(
            "operator_hotels.html",
            hotels=rows,
            notice=notice,
            not_connected=_NOT_CONNECTED,
            new_hotel_href=NEW_HOTEL_PATH,
            display_name=operator.display_name,
            logout_action=LOGOUT_PATH,
        )
    )


async def _hotel_row(hotel: operator_hotels.OperatorHotel) -> dict[str, str]:
    """Строка «Отелей»: подключённый ведёт в чек-лист, неподключённый — в мастер."""
    if hotel.connected_on is None:
        href = f"{NEW_HOTEL_PATH}?{urlencode({'code': hotel.slug})}"
        return {"name": hotel.name, "slug": hotel.slug, "connected": "", "href": href}
    checklist = await checklist_progress(hotel)
    progress = (
        PROGRESS.format(done=checklist.done_count, total=len(checklist.items))
        if checklist is not None
        else ""
    )
    return {
        "name": hotel.name,
        "slug": hotel.slug,
        "connected": hotel.connected_on.strftime("%d.%m.%Y"),
        "href": hotel_path(hotel.slug),
        "progress": progress,
    }
