"""Панель оператора: мастер «Подключить отель» и правка профиля (spec 0097 §4, §5).

- `GET/POST /operator/hotels/new` — шаги «Отель», «Службы», «Номера», «Ресепшен»;
  `?code=<код>` — продолжить оборванное подключение (тенант без конфига).
- `GET/POST /operator/hotels/{hotel_code}/profile` — те же шаги с данными из конфига;
  код, название и подключённые службы не меняются; `?step=<1–4>` — открыть на шаге.

После «Подключить отель» — шаг 5 «Менеджер» (`operator_manager_page`), после «Сохранить» —
«Отели» с плашкой.

Черновик — в форме браузера: каждая кнопка присылает все шаги, сервер до последней кнопки
ничего не пишет. Переход вперёд проверяет пройденные шаги и останавливается на первом
с ошибкой; назад — без проверки. Запись — `tools.onboard_tenant` с актором-оператором
(уведомление основателю — в той же транзакции, что конфиг); своей записи конфига у панели
нет (P-12). JS нет: шаги, «Добавить службу» и «Начать с набора пилота» — кнопки формы.
CSRF-щит каждой формы — `browser.is_cross_origin` до чтения формы (канон `superadmin.py`).
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from starlette.datastructures import FormData

from hospitality.modules.requests import api as requests_api
from hospitality.platform import operator_auth, operator_hotels
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.operator_auth import OperatorContext
from hospitality.platform.operator_hotels import ERR_PLATFORM_HOTEL_CODE_REJECTED
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import browser
from hospitality.staff_portal.operator_form import (
    CODE_RESERVED,
    CODE_TAKEN,
    MANAGER_STEP,
    STEPS,
    TELEGRAM_ONLY,
    HotelForm,
    ServiceRow,
    form_from_config,
    onboarding_plan,
    read_form,
    step_errors,
)
from hospitality.staff_portal.operator_form_values import (
    LANGUAGE_LABELS,
    country_timezones,
    pilot_services,
)
from hospitality.staff_portal.operator_pages import (
    HOTELS_PATH,
    LOGIN_PATH,
    LOGOUT_PATH,
    NEW_HOTEL_PATH,
    manager_path,
    profile_path,
    require_operator_panel_enabled,
)
from hospitality.staff_portal.rendering import render_page
from hospitality.tools.onboard_tenant import (
    HotelAlreadyConnectedError,
    OnboardingError,
    onboard_tenant,
)

logger = get_logger(module=__name__)

_SAVE_STEP: Final = len(STEPS) + 1

# Тексты — founder-review 2026-12-16-pr1194-operator-panel («Отказы мастера»).
_NOT_SAVED: Final = (
    "Отель не записан: данные не прошли проверку. Ничего не изменилось — проверьте шаги "
    "и попробуйте ещё раз."
)
_PILOT_MISSING: Final = "Набора пилота нет на сервере — впишите службы сами."

router = APIRouter(
    prefix="/operator",
    tags=["operator-panel"],
    dependencies=[Depends(require_operator_panel_enabled)],
)


class _Edit(BaseModel):
    """Подключённый отель, чей профиль правят."""

    tenant_id: uuid.UUID
    slug: str
    name: str
    config: TenantConfig
    categories: list[requests_api.RequestCategoryRead]


async def _operator(request: Request) -> OperatorContext | None:
    try:
        return await operator_auth.require_operator(request)
    except AppError:
        return None


def _to_login() -> Response:
    return RedirectResponse(LOGIN_PATH, status_code=303)


@router.get("/hotels/new", response_class=HTMLResponse, summary="Мастер: подключить отель")
async def new_hotel_page(request: Request, code: str = "") -> Response:
    """Шаг 1 пустой; `code` оборванного подключения — с его кодом и названием."""
    operator = await _operator(request)
    if operator is None:
        return _to_login()
    form = HotelForm()
    if code:
        hotel = await operator_hotels.hotel_by_code(code)
        if hotel is not None and hotel.connected_on is None:
            form = form.model_copy(update={"slug": hotel.slug, "name": hotel.name})
    return _page(form, step=1, edit=None, operator=operator)


@router.post("/hotels/new", response_class=HTMLResponse, summary="Мастер: шаг или подключение")
async def new_hotel_submit(request: Request) -> Response:
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    operator = await _operator(request)
    if operator is None:
        return _to_login()
    data = await request.form()
    return await _advance(read_form(data, connected={}), data, operator=operator, edit=None)


@router.get(
    "/hotels/{hotel_code}/profile", response_class=HTMLResponse, summary="Профиль отеля: форма"
)
async def profile_page(request: Request, hotel_code: str, step: str = "") -> Response:
    """`step` — шаг, на котором открыть (вкладки шага 5 ведут сюда); иначе шаг 1."""
    operator = await _operator(request)
    if operator is None:
        return _to_login()
    edit = await _load_edit(hotel_code)
    if isinstance(edit, Response):
        return edit
    form = form_from_config(edit.config, edit.categories, name=edit.name, slug=edit.slug)
    return _page(form, step=min(_step(step, default=1), len(STEPS)), edit=edit, operator=operator)


@router.post(
    "/hotels/{hotel_code}/profile", response_class=HTMLResponse, summary="Профиль отеля: шаг"
)
async def profile_submit(request: Request, hotel_code: str) -> Response:
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    operator = await _operator(request)
    if operator is None:
        return _to_login()
    edit = await _load_edit(hotel_code)
    if isinstance(edit, Response):
        return edit
    data = await request.form()
    connected = {category.key: category.name for category in edit.categories}
    form = read_form(data, connected=connected, previous=edit.config).model_copy(
        update={"slug": edit.slug, "name": edit.name}
    )
    return await _advance(form, data, operator=operator, edit=edit)


async def _load_edit(slug: str) -> _Edit | Response:
    """Подключённый отель; нет такого — 404; подключение не завершено — в мастер."""
    hotel = await operator_hotels.hotel_by_code(slug)
    if hotel is None:
        raise HTTPException(status_code=404)
    if hotel.connected_on is None:
        return RedirectResponse(f"{NEW_HOTEL_PATH}?code={hotel.slug}", status_code=303)
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, hotel.tenant_id)
    with tenant_context(hotel.tenant_id):
        categories = await requests_api.list_categories()
    return _Edit(
        tenant_id=hotel.tenant_id,
        slug=hotel.slug,
        name=hotel.name,
        config=config,
        categories=categories,
    )


def _step(value: object, *, default: int) -> int:
    if isinstance(value, str) and value.isdigit() and 1 <= int(value) <= _SAVE_STEP:
        return int(value)
    return default


async def _advance(
    form: HotelForm, data: FormData, *, operator: OperatorContext, edit: _Edit | None
) -> Response:
    """Одна кнопка формы: служба, набор пилота, переход к шагу или запись."""
    step = min(_step(data.get("step"), default=1), len(STEPS))
    if "add_service" in data:
        form.services.append(ServiceRow())
        return _page(form, step=2, edit=edit, operator=operator)
    if "pilot_set" in data and edit is None:
        return _with_pilot_services(form, operator=operator)
    target = _SAVE_STEP if "save" in data else _step(data.get("go"), default=step)
    if target > step or target == _SAVE_STEP:
        failure = await _first_failure(form, upto=target - 1, edit=edit)
        if failure is not None:
            failed_step, errors, status = failure
            return _page(
                form, step=failed_step, edit=edit, operator=operator, errors=errors, status=status
            )
    if target < _SAVE_STEP:
        return _page(form, step=target, edit=edit, operator=operator)
    return await _save(form, operator=operator, edit=edit)


def _with_pilot_services(form: HotelForm, *, operator: OperatorContext) -> Response:
    """Службы набора пилота, которых в форме ещё нет, — в конец списка шага 2."""
    try:
        pilot = pilot_services()
    except OnboardingError:
        logger.error("operator.pilot_profile_missing")
        return _page(
            form, step=2, edit=None, operator=operator, errors={"services": _PILOT_MISSING}
        )
    present = {row.key for row in form.services}
    form.services.extend(
        ServiceRow(
            key=category.key,
            name=category.name,
            reminder=str(category.reminder_after_minutes or ""),
            hints=category.hints or "",
        )
        for category in pilot
        if category.key not in present
    )
    return _page(form, step=2, edit=None, operator=operator)


async def _first_failure(
    form: HotelForm, *, upto: int, edit: _Edit | None
) -> tuple[int, dict[str, str], int] | None:
    """Первый шаг до `upto` включительно с ошибками: (шаг, ошибки, HTTP-статус)."""
    previous = edit.config if edit is not None else None
    for number in range(1, upto + 1):
        errors = step_errors(form, number, previous=previous)
        status = 422
        if number == 1 and edit is None and "slug" not in errors:
            hotel = await operator_hotels.hotel_by_code(form.slug)
            if hotel is not None and hotel.connected_on is not None:
                errors["slug"], status = CODE_TAKEN, 409
            elif hotel is not None:
                # Оборванная попытка: `onboard_tenant` берёт отель с прежним названием.
                form.name = hotel.name
        if "slug" in errors:
            _log_code_rejected(form.slug, errors["slug"])
        if errors:
            return number, errors, status
    return None


def _log_code_rejected(slug: str, problem: str) -> None:
    reason = {CODE_TAKEN: "taken", CODE_RESERVED: "reserved"}.get(problem, "format")
    logger.info(
        "operator.hotel_code_rejected",
        error_code=ERR_PLATFORM_HOTEL_CODE_REJECTED,
        reason=reason,
        slug=slug,
    )


async def _save(form: HotelForm, *, operator: OperatorContext, edit: _Edit | None) -> Response:
    """Запись тем же `onboard_tenant`, что у команды, с актором; затем — «Отели»."""
    previous = edit.config if edit is not None else None
    try:
        plan = onboarding_plan(
            form, previous=previous, categories=edit.categories if edit is not None else []
        )
        await onboard_tenant(
            slug=form.slug,
            name=form.name if edit is None else None,
            profile=plan.profile,
            reception_phone=plan.reception_phone,
            reception_room_dial=plan.reception_room_dial,
            escalation_category_key=plan.escalation_category_key,
            escalation_telegram_only=plan.escalation_telegram_only,
            actor_user_id=operator.user_id,
            connect_only=edit is None,
        )
    except HotelAlreadyConnectedError:
        _log_code_rejected(form.slug, CODE_TAKEN)
        return _page(
            form, step=1, edit=edit, operator=operator, errors={"slug": CODE_TAKEN}, status=409
        )
    except OnboardingError:
        # Текст ошибки — для терминала и может нести данные формы: в лог не пишется.
        logger.warning("operator.hotel_save_refused", slug=form.slug, edit=edit is not None)
        return _page(
            form, step=len(STEPS), edit=edit, operator=operator, errors={"form": _NOT_SAVED}
        )
    if edit is not None:
        return RedirectResponse(f"{HOTELS_PATH}?saved={form.slug}", status_code=303)
    return RedirectResponse(f"{manager_path(form.slug)}?connected=1", status_code=303)


def _page(
    form: HotelForm,
    *,
    step: int,
    edit: _Edit | None,
    operator: OperatorContext,
    errors: dict[str, str] | None = None,
    status: int | None = None,
) -> Response:
    zones = country_timezones(form.country_code)
    services = form.services or [ServiceRow()]
    return browser.html_page(
        render_page(
            "operator_hotel_form.html",
            form=form,
            services=services,
            step=step,
            steps=list(enumerate(STEPS, start=1)),
            manager_step=(len(STEPS) + 1, MANAGER_STEP),
            manager_href=manager_path(form.slug) if edit is not None else "",
            errors=errors or {},
            edit=edit is not None,
            action=profile_path(form.slug) if edit is not None else NEW_HOTEL_PATH,
            zones=zones if form.timezone in zones or not form.timezone else (form.timezone, *zones),
            languages=list(LANGUAGE_LABELS.items()),
            escalation_choices=[(row.key, row.name) for row in form.services if row.key],
            telegram_only=TELEGRAM_ONLY,
            hotels_path=HOTELS_PATH,
            display_name=operator.display_name,
            logout_action=LOGOUT_PATH,
        ),
        status_code=status or (422 if errors else 200),
    )
