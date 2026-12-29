"""Страницы приглашения сотрудника `/staff/invite/{token}` (spec 0033 §3.4, PR F).

Единственная АНОНИМНАЯ поверхность кабинета: ссылку открывает человек, у
которого ещё нет ни сессии, ни членства, ни тенанта в контексте запроса
(`invite` — служебный сегмент `_STAFF_RESERVED_SEGMENTS`, звено
`TenantResolver` его не резолвит). Поэтому маршруты живут отдельным роутером,
а не рядом со страницами `/staff/{tenant_slug}/…`, где всё проходит через
`pages.page_context`; общая браузерная обвязка — `browser.py`.

Токен ссылки — секрет в пути: он маскируется в access-логе и Sentry
(`shared/logging._SECRET_PATH_PATTERNS`), как токен гостевой bind-ссылки.

Безопасность формы принятия:

- CSRF — тот же щит, что у логина (`browser.is_cross_origin`): cookie-сессии
  здесь ещё нет, SameSite не помогает, и принятие инвайта создаёт сессию —
  проверка `Origin` остаётся единственной браузерной границей.
- Логин задал менеджер (spec 0037 §4), сотрудник вводит только пароль, и
  принятие всегда заводит новую учётку: чужой пароль здесь не проверяется,
  поэтому оракула учёток и обходной двери мимо rate-limit входа у страницы нет.
- Согласие сотрудника на обработку ПД — бумажное: уведомление работника и подпись
  до выдачи логина (`docs/legal/staff-notice.md`, #1417). Гостевая строка согласия
  и политика гостя здесь не показываются — они о гостях, а не о работниках;
  страница лишь напоминает, на чём держится обработка (`STAFF_NOTICE_TEXT`).
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from hospitality.platform import staff_auth, staff_invites
from hospitality.platform.cabinet_sections import CabinetSection, is_open
from hospitality.shared.clientip import client_ip
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import browser, cabinet_mark, team, welcome
from hospitality.staff_portal.queue import hotel_config
from hospitality.staff_portal.rendering import render_page

logger = get_logger(module=__name__)

router = APIRouter(prefix="/invite", tags=["staff-portal"])

STAFF_NOTICE_TEXT: Final = (
    "Ваши данные в кабинете обрабатываются по уведомлению, с которым вас ознакомил отель, "
    "и согласию, которое вы подписали. Не подписывали — скажите менеджеру."
)


def _invalid_page() -> Response:
    """Истёкшая, отозванная, использованная и несуществующая ссылка — один экран
    (причины держателю ссылки неразличимы, ERR-AUTH-004)."""
    return browser.html_page(render_page("invite_invalid.html"), status_code=410)


async def _form_page(
    invitation: staff_invites.InviteInvitation,
    token: str,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    return browser.html_page(
        render_page(
            "invite.html",
            tenant_name=invitation.tenant_name,
            app_mark=await cabinet_mark.slug_page_mark(invitation.tenant_slug),
            tenant_slug=invitation.tenant_slug,
            invited_name=invitation.invited_name,
            staff_login=invitation.login,
            role_label=team.role_label(invitation.role_key),
            action=f"/staff/invite/{token}",
            staff_notice=STAFF_NOTICE_TEXT,
            error=error,
        ),
        status_code=status_code,
    )


@router.get("/{token}", response_class=HTMLResponse, summary="Приглашение: форма принятия")
async def invite_page(token: str) -> Response:
    invitation = await staff_invites.describe_invite(token)
    if invitation is None:
        return _invalid_page()
    return await _form_page(invitation, token)


@router.post("/{token}", response_class=HTMLResponse, summary="Принять приглашение и войти")
async def invite_submit(
    request: Request,
    token: str,
    password: Annotated[str, Form()] = "",
) -> Response:
    """Принятие → сразу вход и очередь заявок (spec 0033 §3.4: «попадает в очередь»).

    Сессия создаётся каноническим `staff_auth.login` по логину из приглашения,
    а не вторым способом выпуска токена (P-12): цена — одна лишняя проверка
    argon2 раз в жизни сотрудника. Успешный автовход ведёт себя как любой
    успешный вход (spec 0037 §3): запоминает отель браузера (cookie
    `staff_hotel`) и отзывает прежнюю сессию этого браузера. Дефолт
    поля пустой — как у логина: урезанный ручной POST должен получить ту же
    HTML-форму, а не JSON-конверт 422.
    """
    if browser.is_cross_origin(request):
        return browser.cross_origin_rejected(request)
    invitation = await staff_invites.describe_invite(token)
    if invitation is None:
        return _invalid_page()
    if not password:
        return await _form_page(invitation, token, error="Введите пароль.", status_code=422)
    try:
        accepted = await staff_invites.accept_invite(token, password=password)
    except AppError as error:
        if error.code == staff_invites.ERR_AUTH_INVITE_INVALID:
            return _invalid_page()
        return await _form_page(
            invitation,
            token,
            error=browser.AUTH_ERROR_MESSAGES.get(
                error.code, "Не получилось принять приглашение. Попробуйте ещё раз."
            ),
            status_code=error.status_code,
        )
    try:
        # Без «Запомнить меня» (spec 0073 §2): ссылку открывают и на общем
        # компьютере; запомнить — при следующем входе галочкой.
        grant = await staff_auth.login(
            accepted.tenant_id,
            accepted.login,
            password,
            client_ip=client_ip(request),
            remember=False,
            device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
        )
    except AppError as error:
        # Вход — отдельная дверь со своим бюджетом попыток (он идёт и по IP, а
        # отель сидит за одним NAT, #207). Учётка уже создана, ссылка уже
        # потреблена — откатывать нечего, поэтому русская страница «войдите
        # сами», а не сырой JSON-конверт (рекомендация Р-1 ревью PR #159).
        logger.warning(
            "staff.invite_login_failed",
            code=error.code,
            user_id=str(accepted.user_id),
            tenant_id=str(accepted.tenant_id),
        )
        return browser.html_page(
            render_page(
                "invite_accepted.html",
                tenant_name=invitation.tenant_name,
                app_mark=await cabinet_mark.slug_page_mark(invitation.tenant_slug),
                staff_login=accepted.login,
                login_url=browser.hotel_login_path(invitation.tenant_slug),
                reason=browser.AUTH_ERROR_MESSAGES.get(
                    error.code, "Войдите на странице входа — учётная запись уже создана."
                ),
            )
        )
    previous_token = request.cookies.get(staff_auth.STAFF_SESSION_COOKIE)
    if previous_token:
        await staff_auth.logout(previous_token)
    response: Response = RedirectResponse(await _landing_path(grant, accepted), status_code=303)
    browser.set_session_cookie(response, grant.session_token)
    browser.set_device_cookie(response, grant.device_token)
    browser.set_hotel_cookie(response, invitation.tenant_slug)
    return response


async def _landing_path(
    grant: staff_auth.StaffSessionGrant, accepted: staff_invites.InviteAcceptResult
) -> str:
    """Куда отправить принявшего: новичка — в Welcome-тренинг, если он у отеля идёт
    (spec 0118 §5), остальных — в очередь отеля из инвайта, а вне набора разделов отеля
    (spec 0087) — на главную.

    Slug берётся из членств свежего логина (в них он уже есть) — второго
    запроса к платформе не нужно. Членство принятого тенанта только что создал
    `accept_invite`, поэтому совпадение гарантировано; фолбэк на выбор отеля
    честнее 500-ки, если членство успели отозвать между двумя запросами.
    """
    for membership in grant.memberships:
        if membership.tenant_id == accepted.tenant_id:
            home = f"/staff/{membership.tenant_slug}"
            config = await hotel_config(accepted.tenant_id)
            usual = f"{home}/requests" if is_open(config, CabinetSection.REQUESTS) else home
            active = await staff_auth.resolve_staff_session(grant.session_token)
            staff = (
                await staff_auth.load_staff_context(active, membership.tenant_slug)
                if active is not None
                else None
            )
            return usual if staff is None else await welcome.entry_path(staff, usual=usual)
    return "/staff/"
