"""Канон страницы отеля (P-12): авторизация `page_context`, рендер `hotel_page`,
«нет доступа» `forbidden_page` и роли страниц.

Страницы разделов живут в `*_pages.py` — по файлу на раздел `readme/`, подключает
их `router.py`. Новая страница копирует канон: `page_context` с ролью отсюда,
ответ — только `hotel_page`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final

from fastapi import Request, Response
from fastapi.responses import RedirectResponse

from hospitality.platform import staff_auth
from hospitality.platform.auth import is_background_read
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import (
    STAFF_SESSION_COOKIE,
    TENANT_SLUG_PATH_PARAM,
    StaffContext,
)
from hospitality.shared.errors import AppError
from hospitality.staff_portal import (
    browser,
    budgets,
    cabinet_mark,
    guest_undelivered_api,
    handover_tails,
    memos,
    problem,
    shell,
    signal,
    staff_help,
)
from hospitality.staff_portal import queue as queue_page
from hospitality.staff_portal.browser import html_page
from hospitality.staff_portal.passkey_notice_api import notice_context
from hospitality.staff_portal.push_api import push_context
from hospitality.staff_portal.rendering import render_page

any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)
# Заселение и карточки Stay — служба ресепшена любого уровня и менеджер (spec 0045 §2).
reception_role: Final = staff_auth.require_role(StaffRole.MANAGER, or_reception=True)
# Сводка дня, журнал и статистика — старший (числа и строки своих служб) и менеджер
# (spec 0045 §3, spec 0065 §2.3).
senior_role: Final = staff_auth.require_role(StaffRole.SENIOR, StaffRole.MANAGER)
# Сотрудники — только менеджер (мини-матрица §3.2, развилка Ф-3 spec 0033).
manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)


async def page_context(
    request: Request, role_dependency: Callable[[Request], Awaitable[StaffContext]]
) -> StaffContext | Response:
    """Канон авторизации страницы кабинета (P-12; PR E/F копируют).

    Та же проверка, что у JSON-действий (`require_role`), но исходы —
    браузерные: 401 (нет/истекла сессия) → редирект на вход этого отеля
    (slug известен из пути, spec 0037 §3), 403 (нет членства/роли,
    несовпадение RLS-контекста) → HTML «нет доступа» вместо JSON-конверта.
    Сверку RLS-контекста запроса с тенантом страницы выполняет сам
    `require_role` (fail-closed, ревью PR #153) — и страницы, и JSON-действия
    под одной защитой. Вход на 401 запоминает адрес страницы (`?next=`), и
    после входа сотрудник возвращается на неё (#1928). На 403 сессия заведомо
    жива (иначе был бы 401) —
    страница показывает «Выйти» и ссылку «войти в этот отель под другим
    логином»: признак `?switch=1` нужен из-за случая «не та роль», где
    членство есть и вход без признака вернул бы 303 в тот же кабинет.
    """
    tenant_slug = str(request.path_params[TENANT_SLUG_PATH_PARAM])
    try:
        return await role_dependency(request)
    except AppError as error:
        if error.status_code == 401:
            login = browser.hotel_login_path(tenant_slug, next_path=_return_path(request))
            return RedirectResponse(login, status_code=303)
        return forbidden_page(tenant_slug)


def _return_path(request: Request) -> str | None:
    """Куда вернуть после входа (#1928): ссылка из уведомления при истёкшей сессии ведёт на
    вход, а после него — на заявку или записку, а не на «Обзор». Только GET и только свой
    адрес этого отеля (`browser.safe_next`). Фоновое чтение — опрос фрагмента или
    сигнала (`auth.is_background_read`) — страницей не является: после входа человек
    оказался бы на куске страницы."""
    if request.method != "GET" or is_background_read(request.scope):
        return None
    tenant_slug = str(request.path_params[TENANT_SLUG_PATH_PARAM])
    path = request.url.path.rstrip("/")
    if path == f"/staff/{tenant_slug}" or path.endswith("/fragment"):
        return None  # «Обзор» — и так обычный вход, а новичка вход ведёт на его шаг
    query = request.url.query
    target = f"{request.url.path}?{query}" if query else request.url.path
    return browser.safe_next(tenant_slug, target)


async def own_cabinet_redirect(request: Request) -> Response | None:
    """«Обзор» чужого отеля по старой ссылке (#1943): живая сессия без активного членства в
    этом отеле и ровно с одним — в другом → 303 на `/staff/`, он ведёт в свой кабинет.
    Иначе `None` — прежний 403: «не та роль» (членство здесь есть), несколько членств
    (`/staff/` показал бы выбор, а кнопка «В мой кабинет» и так на странице) или ни одного."""
    token = request.cookies.get(STAFF_SESSION_COOKIE)
    active = await staff_auth.resolve_staff_session(token) if token else None
    if active is None:
        return None
    tenant_slug = str(request.path_params[TENANT_SLUG_PATH_PARAM])
    if await staff_auth.load_staff_context(active, tenant_slug) is not None:
        return None
    if len(await staff_auth.list_memberships(active.user_id)) != 1:
        return None
    return RedirectResponse("/staff/", status_code=303)


def forbidden_page(tenant_slug: str) -> Response:
    """HTML «нет доступа» с выходом и входом под другим логином (канон `page_context`)."""
    return html_page(
        render_page(
            "forbidden.html",
            show_logout=True,
            switch_url=browser.hotel_login_path(tenant_slug, switch=True),
        ),
        status_code=403,
    )


async def hotel_page(
    staff: StaffContext, template: str, *, status_code: int = 200, **context: Any
) -> Response:
    """Страница отеля: каркас с сигналом кабинета (spec 0039 §3.1).

    Сигнал обязан звучать на КАЖДОЙ странице отеля — ЧП может прийти, пока
    ресепшен заселяет гостя, — поэтому страницы отеля рендерятся только
    отсюда: новая страница, отданная мимо, молча осталась бы без сигнала.
    Страницы входа, приглашения и «нет доступа» сюда не ходят: опрашивать
    сигнал там нечем (нет сессии или членства). Каркас с боковым меню (#462) —
    тоже только отсюда: меню строится по роли вошедшего и по конфигу отеля
    («Товары и меню» — только при открытом каталоге room service, spec 0038 Р-10).
    """
    config = await queue_page.tenant_config(staff)
    # Каркас v3 (#635): число открытых заявок у пункта меню и «Сменить отель»
    # при нескольких членствах — на каждой странице отеля, поэтому здесь.
    memberships = await staff_auth.list_memberships(staff.user_id)
    return html_page(
        render_page(
            template,
            # Знак отеля, иконка и подпись приложения (spec 0115); None — общие.
            app_mark=cabinet_mark.page_mark(staff.tenant_slug, config),
            signal=signal.signal_context(staff.tenant_slug),
            signal_calls=signal.calls_staff(config),
            # Уведомления на телефон (spec 0050): None — пуша на контуре нет.
            push=push_context(staff.tenant_slug),
            # Плашка о привязке устройства подписи (spec 0077 §4): на каждой странице,
            # пока владелец не ответил «Это я» или «Это не я»; None — нечего показать.
            passkey_notice=await notice_context(staff, config),
            # «Гостю не ушло сообщение» (spec 0102 §4.2, #1571): тем, кто видит заявку,
            # пока кто-то не ответил «Сообщили гостю»; None — нечего показать.
            guest_undelivered=await guest_undelivered_api.notice_context(staff),
            # «Помощник» (spec 0094 §2): кнопка и панель; None — кнопки нет.
            staff_help=staff_help.layout_context(staff, config),
            # «Сообщить о проблеме» в подвале (spec 0097): шаблон этой страницы — в ссылке.
            problem_href=problem.footer_href(staff.tenant_slug, template),
            shell=shell.shell_context(
                staff,
                template,
                config,
                open_requests=await shell.open_requests_count(staff, config),
                memos_waiting=await memos.waiting_count(staff, config),
                # «Гость выехал, хвост не закрыт» (spec 0103 §5) — у «Передачи смены».
                tails_departed=await handover_tails.departed_count(staff, config),
                several_hotels=len(memberships) > 1,
                budgets=await budgets.nav_open(staff, config),
            ),
            **context,
        ),
        status_code=status_code,
    )
