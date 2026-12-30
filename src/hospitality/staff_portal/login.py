"""Вход и выход кабинета: общий вход по коду отеля, вход отеля, выбор, выход (spec 0037 §3).

Галочка «Запомнить меня» (стоит по умолчанию, #1443) и продление короткой
сессии кнопкой «Продолжить работу» (`…/api/session/keepalive`) — spec 0073:
без галочки кабинет после простоя запирается, сигнал при этом звенит дальше.

Вход — со страницы своего отеля `/staff/{tenant_slug}/login`: логин уникален
только внутри отеля (spec 0037 §2), поэтому отель выбирается до логина, а не
после. Новичка, чей Welcome-тренинг не пройден, вход ведёт на его шаг, а не на
«Обзор» (`welcome.entry_path`, spec 0118 §5). Увела на вход истёкшая сессия —
после входа назад, на ту же страницу: `?next=` и скрытое поле формы, только
свой адрес этого отеля (`browser.safe_next`, #1928).
Помнить адрес своего отеля сотрудник не обязан — общий вход `/staff/login` ведёт
туда по коду отеля (это slug тенанта) или по cookie `staff_hotel`, которую ставит
успешный вход (`browser.set_hotel_cookie`).

Цепочка `GET /staff/login` (порядок — контракт spec 0037 §3):

1. `?hotel=<код>` — разбирается первым и без оглядки на cookie (иначе «Другой
   отель» возвращал бы на прежний): найден → 303 на вход отеля, нет → форма
   кода с ошибкой;
2. `?change=1` — форма кода, cookie не смотрится по той же причине;
3. cookie с существующим отелем → 303 на вход отеля;
4. иначе — форма кода.

Сессия у человека в двух отелях — два User, а cookie сессии одна: поэтому вход
отеля при живой сессии ведёт в кабинет только при членстве в ЭТОМ отеле и без
`?switch=1`, а успешный вход отзывает прежнюю сессию браузера (иначе она
дожила бы до TTL без владельца). Неуспешный вход её не трогает.

Маршруты регистрируются раньше шаблонных путей `/{tenant_slug}` (порядок —
контракт README пакета); CSRF-щит форм и cookie — `browser.py`. `/staff` без
слэша живёт в `router.py`: путь «пустой» в роутере без префикса FastAPI не
регистрирует.
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import STAFF_SESSION_COOKIE, StaffHotel
from hospitality.shared.clientip import client_ip
from hospitality.shared.errors import AppError
from hospitality.staff_portal import browser, cabinet_mark, team, welcome
from hospitality.staff_portal.rendering import render_page

router = APIRouter(tags=["staff-portal"])

_UNKNOWN_HOTEL = (
    "Отель с таким кодом не найден. Код пишется латиницей — проверьте раскладку "
    "или спросите менеджера."
)


async def _code_form(
    *, hotel_code: str = "", error: str | None = None, status_code: int = 200
) -> Response:
    return browser.html_page(
        render_page(
            "hotel_code.html",
            # На сервере одного отеля общий вход — тоже его страница (spec 0115 §4).
            app_mark=await cabinet_mark.hotel_page_mark(await staff_auth.sole_hotel()),
            hotel_code=hotel_code,
            error=error,
        ),
        status_code=status_code,
    )


async def unknown_hotel(hotel_code: str) -> Response:
    """404 неизвестного отеля — формой кода с ошибкой, а не JSON-конвертом:
    сюда попадают руками набранный адрес и ссылка с опечаткой (spec 0037 §3)."""
    return await _code_form(hotel_code=hotel_code, error=_UNKNOWN_HOTEL, status_code=404)


async def _login_form(
    hotel: StaffHotel,
    *,
    other_session: bool,
    remember: bool,
    next_path: str | None = None,
    staff_login: str = "",
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    return browser.html_page(
        render_page(
            "login.html",
            tenant_name=hotel.name,
            app_mark=await cabinet_mark.hotel_page_mark(hotel),
            action=browser.hotel_login_path(hotel.slug),
            next_path=next_path,
            other_session=other_session,
            staff_login=staff_login,
            remember=remember,
            idle_phrase=browser.short_idle_phrase(),
            error=error,
        ),
        status_code=status_code,
    )


def _redirect(path: str) -> Response:
    return RedirectResponse(path, status_code=303)


async def _remembered_hotel(request: Request) -> StaffHotel | None:
    """Отель из cookie `staff_hotel`, если он ещё существует."""
    slug = request.cookies.get(browser.STAFF_HOTEL_COOKIE)
    return await staff_auth.find_hotel(slug) if slug else None


async def _live_session(request: Request) -> staff_auth.ActiveStaffUser | None:
    token = request.cookies.get(STAFF_SESSION_COOKIE)
    return await staff_auth.resolve_staff_session(token) if token else None


@router.get("/login", response_class=HTMLResponse, summary="Общий вход: код отеля")
async def hotel_code_page(request: Request) -> Response:
    """Один адрес входа для всех отелей (spec 0037 §3; цепочка — докстринг модуля).

    Код отеля — это slug: ввод приводится к нему trim + нижний регистр, поэтому
    slug заводится строчным (рунбук онбординга). Форма отправляется GET сюда
    же, данных не меняет — CSRF-щит не нужен."""
    hotel_code = request.query_params.get("hotel")
    if hotel_code is not None:
        if not hotel_code.strip():
            return await _code_form()
        hotel = await staff_auth.find_hotel(hotel_code.strip().lower())
        if hotel is None:
            return await unknown_hotel(hotel_code.strip())
        return _redirect(browser.hotel_login_path(hotel.slug))
    if request.query_params.get("change") != "1":
        hotel = await _remembered_hotel(request)
        if hotel is not None:
            return _redirect(browser.hotel_login_path(hotel.slug))
    return await _code_form()


@router.post("/login", include_in_schema=False)
async def legacy_login_submit() -> Response:
    """Форма email + пароль, открытая до перехода на логины (вкладка из дня
    деплоя), отправляет POST сюда: вместо JSON-конверта 405 — общий вход.
    Данных не читает и не меняет, поэтому CSRF-щит не нужен."""
    return _redirect("/staff/login")


@router.get(
    "/{tenant_slug}/login", response_class=HTMLResponse, summary="Вход отеля: логин + пароль"
)
async def hotel_login_page(request: Request, tenant_slug: str) -> Response:
    """Живая сессия с членством в этом отеле и без `?switch=1` → кабинет;
    живая сессия иначе → форма со строкой «открыт кабинет под другим
    логином»; без сессии признак ничего не меняет (spec 0037 §3)."""
    hotel = await staff_auth.find_hotel(tenant_slug)
    if hotel is None:
        return await unknown_hotel(tenant_slug)
    next_path = browser.safe_next(hotel.slug, request.query_params.get("next"))
    active = await _live_session(request)
    if active is not None and request.query_params.get("switch") != "1":
        staff = await staff_auth.load_staff_context(active, hotel.slug)
        if staff is not None:
            return _redirect(next_path or await welcome.entry_path(staff))
    # Галочка стоит по умолчанию (spec 0073 §2, #1443); на стойке её снимают.
    return await _login_form(
        hotel, other_session=active is not None, remember=True, next_path=next_path
    )


@router.post(
    "/{tenant_slug}/login", response_class=HTMLResponse, summary="Вход: логин + пароль → сессия"
)
async def hotel_login_submit(
    request: Request,
    tenant_slug: str,
    login: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    remember: Annotated[str, Form()] = "",
    next_field: Annotated[str, Form(alias="next")] = "",
) -> Response:
    """Успех → cookie сессии, отеля и знакомого устройства (#402), прежняя
    сессия браузера отозвана, 303 в кабинет отеля; отказ → та же форма с
    текстом ошибки и статусом отказа.
    Дефолты полей пустые: урезанный ручной POST получает HTML-форму, а не
    JSON-конверт 422 — поэтому и галочка строкой: запомненная сессия только
    при `remember=1`, любое другое значение — короткая (spec 0073 §2)."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    hotel = await staff_auth.find_hotel(tenant_slug)
    if hotel is None:
        return await unknown_hotel(tenant_slug)
    previous_token = request.cookies.get(STAFF_SESSION_COOKIE)
    remember_me = remember == "1"
    next_path = browser.safe_next(hotel.slug, next_field)
    if not login.strip() or not password:
        error: str | None = "Введите логин и пароль."
        status_code = 422
    else:
        try:
            grant = await staff_auth.login(
                hotel.tenant_id,
                login,
                password,
                client_ip=client_ip(request),
                remember=remember_me,
                device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
            )
        except AppError as rejected:
            error = browser.AUTH_ERROR_MESSAGES.get(
                rejected.code, "Не получилось войти. Попробуйте ещё раз."
            )
            status_code = rejected.status_code
        else:
            if previous_token:
                await staff_auth.logout(previous_token)
            response = _redirect(
                await welcome.login_path(grant.session_token, hotel.slug, next_path=next_path)
            )
            browser.set_session_cookie(response, grant.session_token)
            browser.set_hotel_cookie(response, hotel.slug)
            browser.set_device_cookie(response, grant.device_token)
            return response
    return await _login_form(
        hotel,
        other_session=await _live_session(request) is not None,
        staff_login=login.strip(),
        remember=remember_me,
        next_path=next_path,
        error=error,
        status_code=status_code,
    )


@router.get(
    "/", response_class=HTMLResponse, summary="Кабинет своего отеля (выбор — если их несколько)"
)
async def select_tenant(request: Request) -> Response:
    """Одно активное членство → 303 в кабинет: выбора как шага нет (spec 0037
    §3). Список остаётся старым учёткам с несколькими членствами."""
    active = await _live_session(request)
    if active is None:
        return _redirect("/staff/login")
    memberships = await staff_auth.list_memberships(active.user_id)
    if len(memberships) == 1:
        staff = await staff_auth.load_staff_context(active, memberships[0].tenant_slug)
        if staff is not None:
            return _redirect(await welcome.entry_path(staff))
    return browser.html_page(
        render_page(
            "select_tenant.html",
            app_mark=await cabinet_mark.hotel_page_mark(await staff_auth.sole_hotel()),
            display_name=active.display_name,
            memberships=[
                {
                    "tenant_slug": membership.tenant_slug,
                    "tenant_name": membership.tenant_name,
                    "role_label": team.role_label(
                        membership.role_key, platform_admin=active.is_platform_admin
                    ),
                }
                for membership in memberships
            ],
        )
    )


@router.post("/logout", summary="Выход: погасить сессию и cookie")
async def logout_submit(request: Request) -> Response:
    """Выход ведёт на вход отеля из cookie `staff_hotel`, без неё — на общий
    вход; cookie отеля остаётся (spec 0037 §3)."""
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    token = request.cookies.get(STAFF_SESSION_COOKIE)
    if token:
        await staff_auth.logout(token)
    hotel = await _remembered_hotel(request)
    response = _redirect(browser.hotel_login_path(hotel.slug) if hotel else "/staff/login")
    browser.clear_session_cookie(response)
    return response


_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)


@router.post(
    "/{tenant_slug}/api/session/keepalive",
    status_code=204,
    summary="«Продолжить работу»: продлить короткую сессию",
)
async def session_keepalive(request: Request) -> Response:
    """Кнопка плашки «через 2 минуты кабинет запрётся» (spec 0073 §2).

    Продлевает звено резолвера (`platform/auth.py`), как любое действие: `POST`
    не фоновое чтение. Здесь — только CSRF-щит JSON-действий и живая сессия с
    членством; запертая — 401 конвертом: отпирает только вход."""
    browser.require_json_same_origin(request)
    await _any_role(request)
    return Response(status_code=204)
