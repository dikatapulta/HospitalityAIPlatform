"""Аутентификация персонала: login, сессии, роли, деактивация (spec 0033 §3, ADR-008 §1).

Staff-половина модели идентичности: отель + логин + пароль → `StaffSession`
(opaque-токен ≥ 256 бит, в БД только SHA-256; вход — со страницы своего отеля,
spec 0037 §3), активный тенант — атрибут запроса (slug в пути кабинета),
membership и роль проверяются на КАЖДОМ запросе (`require_role`).
Потребители — страницы кабинета (`staff_portal/`) и звено `TenantResolver`
кабинета (`platform/auth.py`). Пароли, формат логина и rate-limit входа —
в `staff_credentials.py` (R-3, ревью PR #153).

Отказ входа не различим снаружи (нет логина / неверный пароль — один ответ
ERR-AUTH-001, время выравнено фиктивным verify) — перечисление логинов
запрещено. Логин — PII: в логи не пишется никогда (правило 2 PII_REGISTRY).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Final

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.models import (
    AiRecipient,
    MembershipStatus,
    StaffRole,
    StaffSession,
    Tenant,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.sales_access import SalesAccess
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_credentials import (
    TIMING_EQUALIZER_HASH,
    parse_password_external_id,
    password_external_id,
    require_login_format,
    reserve_login_attempt,
    verify_password,
)
from hospitality.platform.staff_devices import known_device_key, remember_device
from hospitality.platform.staff_invites import revoke_issued_invites
from hospitality.platform.staff_passkeys import PasskeyRevokeReason, revoke_user_passkeys
from hospitality.platform.staff_services import (
    has_housekeeping,
    has_reception,
    sees_all_services,
)
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.hash_slots import HashKind, hash_slot
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_staff_login
from hospitality.shared.tenancy import current_tenant_id_or_none

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_INVALID_CREDENTIALS = "ERR-AUTH-001"
ERR_AUTH_SESSION_INVALID = "ERR-AUTH-002"
ERR_AUTH_FORBIDDEN = "ERR-AUTH-003"
ERR_AUTH_USER_DEACTIVATED = "ERR-AUTH-005"
ERR_AUTH_USER_NOT_FOUND = "ERR-AUTH-008"

# Имя cookie сессии кабинета — контракт между этим модулем и staff_portal
# (PR C серии 0033): HttpOnly + Secure + SameSite=Lax ставит слой страниц.
STAFF_SESSION_COOKIE: Final = "staff_session"

# Имя path-параметра тенанта в URL кабинета `/staff/{tenant_slug}/…` (§3.3).
TENANT_SLUG_PATH_PARAM: Final = "tenant_slug"

# Ключ ASGI `scope["state"]`, под которым звено TenantResolver кабинета
# (`platform/auth.py`) кладёт готовый StaffContext запроса: резолвер уже
# проверил сессию и членство — `require_role` не повторяет те же 2 запроса
# (дедуп 4 платформенных запросов на запрос, рекомендация ревью PR #153).
# Состояние живёт ровно один запрос — Starlette создаёт scope["state"] заново.
STAFF_CONTEXT_STATE_KEY: Final = "staff_context"

# Длина колонки `tenants.slug` (models.Tenant): длиннее — заведомо не отель.
_SLUG_MAX_LENGTH: Final = 63

# last_used_at обновляется не чаще раза в этот интервал — канон
# GuestSession.last_used_at (не писать в БД на каждый poll очереди заявок).
_LAST_USED_REFRESH_SECONDS: Final = 300
# У короткой сессии (spec 0073 §2) — раз в минуту: при пяти минутах
# «15 минут простоя» были бы 10–15.
_SHORT_REFRESH_SECONDS: Final = 60


class StaffHotel(BaseModel):
    """Отель на входе в кабинет: его код (slug) и название (spec 0037 §3)."""

    tenant_id: uuid.UUID
    slug: str
    name: str


class StaffMembership(BaseModel):
    """Активное членство сотрудника: куда можно войти и кем (ADR-008 §1)."""

    tenant_id: uuid.UUID
    tenant_slug: str
    tenant_name: str
    role_key: StaffRole


class StaffSessionGrant(BaseModel):
    """Итог успешного логина. `session_token` показывается ровно один раз:
    в БД только хэш; membership'ы — для редиректа после входа (принятие
    приглашения ведёт в очередь отеля из своего членства). `device_token` —
    токен знакомого устройства для cookie браузера (spec 0033 §3.3, #402)."""

    session_token: str
    user_id: uuid.UUID
    display_name: str
    memberships: list[StaffMembership]
    device_token: str


class ActiveStaffUser(BaseModel):
    """Валидная сессия кабинета — личность БЕЗ тенанта (сессия принадлежит
    User; тенант — атрибут запроса, проверяется отдельно в `require_role`)."""

    session_id: uuid.UUID
    user_id: uuid.UUID
    display_name: str
    is_platform_admin: bool
    # Короткая сессия (spec 0073): когда запрётся и заперта ли уже; запертую
    # резолвер отдаёт только фоновому чтению. У запомненной `locks_at` — None.
    locked: bool = False
    locks_at: datetime | None = None


class StaffAudience(BaseModel):
    """Кого зовёт сигнал кабинета: отель, уровень и службы (spec 0050 §6).

    Узкая часть `StaffContext` без сессии и личности: сигнал
    (`staff_portal/signal.py`) и права доски выездов решают «кого звать» только
    по ней. Поэтому рассылка пуша в воркере строит ответ сигнала без входа
    сотрудника — один раз на группу с одинаковыми уровнем и службами (значение
    хэшируемое и служит ключом группы).
    """

    model_config = ConfigDict(frozen=True)

    tenant_id: uuid.UUID
    role_key: StaffRole
    # Службы членства — ключи категорий заявок (spec 0045 §2); у менеджера пусто.
    service_keys: frozenset[str] = frozenset()

    @property
    def is_reception(self) -> bool:
        """Служба ресепшена у сотрудника любого уровня: заселение и все заявки."""
        return has_reception(self.service_keys)

    @property
    def is_housekeeping(self) -> bool:
        """Служба уборки у сотрудника любого уровня: шаги пути номера (spec 0046 §4)."""
        return has_housekeeping(self.service_keys)

    @property
    def sees_all_services(self) -> bool:
        """Ресепшен или менеджер: заявки всех служб и третья ступень лестницы."""
        return sees_all_services(self.role_key, self.service_keys)


class StaffContext(StaffAudience):
    """Актор запроса кабинета: кто действует, в каком тенанте и какой ролью.

    Возвращается `require_role` — страницы берут отсюда actor для логов
    (`user_id` в каждом действии кабинета, spec 0033 §9) и `acting_user`
    доменных операций (`actor()`). `login` — логин отеля этого тенанта
    (spec 0037 §6) для журнала изменений (spec 0041 §2.3); None — учётка
    без логина. PII: в логи не пишется. Отель, уровень и службы — из
    `StaffAudience`.
    """

    session_id: uuid.UUID
    user_id: uuid.UUID
    display_name: str
    is_platform_admin: bool
    tenant_slug: str
    tenant_name: str
    login: str | None = None
    # Состояние короткой сессии для ответа сигнала (spec 0073 §3).
    session_locked: bool = False
    session_locks_at: datetime | None = None
    # Отметки согласия на ИИ-разделы этого отеля (spec 0082 §2.1) — с членством.
    ai_consents: frozenset[AiRecipient] = frozenset()
    # Отметка доступа к «Продажам» (spec 0098 §9) — с членством; пустая — раздела нет.
    sales_access: SalesAccess = SalesAccess()
    # Отметка доступа к табелю (spec 0096 §8) — с членством; None — раздела нет. У суперадмина
    # её нет никогда: он настраивает источник, а не читает табель.
    timesheet_access: TimesheetAccess | None = None
    # Отметка доступа к «Ответам на отзывы» (spec 0111 §4) — с членством; менеджеру раздел
    # открыт и без неё, суперадмину не открыт вовсе.
    reviews_access: bool = False
    # С какого момента человек в этом отеле — членство, а не учётка: по нему Welcome-тренинг
    # узнаёт новичка (spec 0118 §5). None — контекст собран не из базы.
    joined_at: datetime | None = None

    def has_ai_consent(self, recipient: AiRecipient) -> bool:
        """Можно ли отдавать тексты этого человека получателю (spec 0082 §2.3).

        Суперадмину — всегда: он сам оператор, а не работник отеля (§2.2)."""
        return self.is_platform_admin or recipient in self.ai_consents

    def actor(self) -> StaffActor:
        """Личность для доменной операции кабинета (`acting_user`)."""
        return StaffActor(
            user_id=self.user_id,
            display_name=self.display_name,
            login=self.login,
            service_keys=self.service_keys,
        )


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _rejected_credentials() -> AppError:
    record_staff_login("rejected")
    return AppError(
        code=ERR_AUTH_INVALID_CREDENTIALS,
        message="Invalid login or password",
        status_code=401,
    )


async def find_hotel(slug: str) -> StaffHotel | None:
    """Отель по slug — он же «код отеля» на входе (spec 0037 §3, GLOSSARY).

    Сравнение точное: введённый руками код приводит к slug страница
    (`staff_portal/login.py`), а адрес из пути и cookie уже slug. Slug не
    секрет (он в гостевом QR), поэтому «нет такого отеля» отвечает честно:
    оракула это не добавляет."""
    if "\x00" in slug or len(slug) > _SLUG_MAX_LENGTH:
        # Отеля с таким slug быть не может, а NUL Postgres не примет вовсе (500):
        # адрес и код приходят на анонимную дверь кем угодно набранными.
        return None
    async with platform_session_scope() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == slug))
    if tenant is None:
        return None
    return StaffHotel(tenant_id=tenant.id, slug=tenant.slug, name=tenant.name)


async def sole_hotel() -> StaffHotel | None:
    """Единственный отель сервера; отелей несколько или ни одного — None (spec 0115 §4).

    На сервере одного отеля общий адрес входа — тоже его страница: значок «На экран „Домой“»
    берётся с неё."""
    async with platform_session_scope() as session:
        tenants = (await session.scalars(select(Tenant).limit(2))).all()
    if len(tenants) != 1:
        return None
    tenant = tenants[0]
    return StaffHotel(tenant_id=tenant.id, slug=tenant.slug, name=tenant.name)


async def login(
    tenant_id: uuid.UUID,
    staff_login: str,
    password: str,
    *,
    client_ip: str,
    remember: bool = False,
    device_token: str | None = None,
) -> StaffSessionGrant:
    """Вход по логину отеля + паролю → новая сессия кабинета (spec 0037 §3).

    `remember` — галочка «Запомнить меня» (spec 0073): без неё сессия короткая
    и запирается после простоя. Умолчание — короткая, как у колонки БД:
    вызов, забывший про галочку, не получит 30 дней.

    Логин ищется только в этом отеле: `BORM` соседнего отеля — другая учётка.
    Отказы: ERR-AUTH-012 (не тот формат — до поиска и без траты бюджета:
    пароль не проверялся, а формат не секрет), ERR-AUTH-001 (нет логина /
    неверный пароль — неразличимы, время выравнено), ERR-AUTH-005
    (деактивирован), ERR-AUTH-006 (rate-limit), ERR-PLATFORM-015 (место argon2 не
    освободилось — пароль не проверялся, бюджет цел). Каждый логин — новая сессия
    (второе устройство — норма); отзыв разом — деактивация.

    Бюджет попыток тратят только отказы ERR-AUTH-001 (`LoginAttempt.failed`,
    issue #207): успешный вход и отказ деактивированному пароль доказали, их
    попытка, занятая до пароля (#1133), возвращается.
    Выдуманный логин не тратит бюджет настоящих учёток с того же адреса (#486).
    `device_token` — токен знакомого устройства из cookie браузера: знакомый
    этому логину браузер идёт мимо ключей учётки и IP со своим ключом, успешный
    вход делает браузер знакомым (`staff_devices`, spec 0033 §3.3, #402).
    Суперадмина эта дверь не пускает — ERR-AUTH-001, его вход —
    `staff_superadmin.superadmin_login` с кодом из приложения (spec 0044 §3).
    """
    staff_login = require_login_format(staff_login)
    device_key = await known_device_key(device_token, tenant_id, staff_login)
    # Место argon2 — до резерва попытки и до транзакции (staff_credentials, #1765):
    # отказ «занято» не тратит бюджет и не держит соединение базы.
    async with hash_slot(HashKind.ARGON2):
        return await _login_in_slot(
            tenant_id,
            staff_login,
            password,
            client_ip=client_ip,
            remember=remember,
            device_token=device_token,
            device_key=device_key,
        )


async def _login_in_slot(
    tenant_id: uuid.UUID,
    staff_login: str,
    password: str,
    *,
    client_ip: str,
    remember: bool,
    device_token: str | None,
    device_key: str | None,
) -> StaffSessionGrant:
    """Тело `login` под занятым местом argon2: резерв попытки, пароль, сессия."""
    attempt = await reserve_login_attempt(tenant_id, staff_login, client_ip, device_key=device_key)
    token = secrets.token_urlsafe(32)
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(UserIdentity, User)
                .join(User, UserIdentity.user_id == User.id)
                .where(
                    UserIdentity.kind == UserIdentityKind.PASSWORD,
                    UserIdentity.external_id == password_external_id(tenant_id, staff_login),
                )
            )
        ).one_or_none()
        secret_hash = row[0].secret_hash if row is not None else None
        if row is None or secret_hash is None:
            await verify_password(password, TIMING_EQUALIZER_HASH)
            logger.warning("staff.login", outcome="rejected", reason="unknown_login")
            await attempt.failed(known_login=False)
            raise _rejected_credentials()
        _, user = row
        if not await verify_password(password, secret_hash):
            logger.warning(
                "staff.login", outcome="rejected", reason="bad_password", user_id=str(user.id)
            )
            await attempt.failed(known_login=True)
            raise _rejected_credentials()
        if user.is_platform_admin:
            # Суперадмин входит только своей дверью с кодом из приложения
            # (spec 0044 §3): здесь пароль без кода открыл бы кабинет. Ответ —
            # как на неверный пароль, попытка списывается.
            logger.warning(
                "staff.login",
                outcome="rejected",
                reason="superadmin_wrong_door",
                user_id=str(user.id),
            )
            await attempt.failed(known_login=True)
            raise _rejected_credentials()
        await attempt.proved()
        if user.status is not UserStatus.ACTIVE:
            logger.warning(
                "staff.login", outcome="rejected", reason="deactivated", user_id=str(user.id)
            )
            record_staff_login("rejected")
            raise AppError(
                code=ERR_AUTH_USER_DEACTIVATED,
                message="User is deactivated",
                status_code=403,
            )
        staff_session = StaffSession(
            user_id=user.id,
            token_hash=_hash_token(token),
            expires_at=utc_now() + timedelta(days=get_settings().staff_session_absolute_ttl_days),
            remembered=remember,
        )
        session.add(staff_session)
        await session.flush()
        memberships = await _load_active_memberships(session, user.id)
        device_token = await remember_device(session, device_token, user.id)
    logger.info(
        "staff.login",
        outcome="ok",
        user_id=str(user.id),
        session_id=str(staff_session.id),
        memberships=len(memberships),
        remembered=remember,
        known_device=device_key is not None,
    )
    record_staff_login("ok")
    return StaffSessionGrant(
        session_token=token,
        user_id=user.id,
        display_name=user.display_name,
        memberships=memberships,
        device_token=device_token,
    )


async def resolve_staff_session(token: str, *, background: bool = False) -> ActiveStaffUser | None:
    """Валидность сессии НА КАЖДОМ запросе; любой невалидный исход — None.

    Проверяется всё разом (канон guests.resolve_session): хэш найден, не
    отозвана, absolute-срок (`expires_at`) не вышел, idle-срок по
    `last_used_at` не вышел, User активен. Активность продлевает idle-срок
    (запись — не чаще раза в `_LAST_USED_REFRESH_SECONDS`).
    Контракт резолвера (ADR-008 §6): валидная идентичность или None,
    закрыто по умолчанию — этим же контрактом её подключает TenantResolver.

    Короткая сессия (без «Запомнить меня», spec 0073 §2) по простою не
    истекает, а запирается: `background=True` — фоновое чтение (опрос сигнала,
    `fetch` на чтение) — получает её с `locked=True`, остальные — None, как
    истёкшую. Короткую продлевает только действие человека (`background=False`),
    запертую — ничто: отпирает новый вход. Запертая истекает через
    `staff_session_locked_ttl_hours` (#969).

    `last_acted_at` двигает только действие человека, у любой сессии: по нему видно,
    кто сегодня работал в кабинете сам (`staff_logins.staff_acted_since`).
    """
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(StaffSession, User)
                .join(User, StaffSession.user_id == User.id)
                .where(StaffSession.token_hash == _hash_token(token))
            )
        ).one_or_none()
        if row is None:
            return None
        staff_session, user = row
        now = utc_now()
        settings = get_settings()
        remembered = staff_session.remembered
        if remembered:
            idle_limit = timedelta(days=settings.staff_session_idle_ttl_days)
        else:
            idle_limit = timedelta(minutes=settings.staff_session_short_idle_minutes)
        idle_over = now - staff_session.last_used_at > idle_limit
        # Запертая живёт свой срок, а не до `expires_at` (#969): унесённая
        # cookie читает экран стойки не дольше него.
        locked_ttl = timedelta(hours=settings.staff_session_locked_ttl_hours)
        if (
            staff_session.revoked_at is not None
            or now >= staff_session.expires_at
            or (idle_over and remembered)
            or (not remembered and now - staff_session.last_used_at > idle_limit + locked_ttl)
            or user.status is not UserStatus.ACTIVE
        ):
            return None
        if idle_over and not background:
            return None
        refresh_seconds = _LAST_USED_REFRESH_SECONDS if remembered else _SHORT_REFRESH_SECONDS
        if (
            not idle_over
            and (remembered or not background)
            and (now - staff_session.last_used_at).total_seconds() > refresh_seconds
        ):
            staff_session.last_used_at = now
        # Отдельно от `last_used_at`: опрос открытой вкладки подвинул бы его раньше
        # человека, и его действие отметки не оставило бы.
        acted_at = staff_session.last_acted_at
        if not background and (
            acted_at is None or (now - acted_at).total_seconds() > refresh_seconds
        ):
            staff_session.last_acted_at = now
        return ActiveStaffUser(
            session_id=staff_session.id,
            user_id=user.id,
            display_name=user.display_name,
            is_platform_admin=user.is_platform_admin,
            locked=idle_over,
            locks_at=None if remembered else staff_session.last_used_at + idle_limit,
        )


async def logout(token: str) -> None:
    """Погасить сессию по токену; идемпотентно (повторный logout — no-op)."""
    async with platform_session_scope() as session:
        staff_session = await session.scalar(
            select(StaffSession).where(
                StaffSession.token_hash == _hash_token(token),
                StaffSession.revoked_at.is_(None),
            )
        )
        if staff_session is None:
            return
        staff_session.revoked_at = utc_now()
    logger.info(
        "staff.logout", user_id=str(staff_session.user_id), session_id=str(staff_session.id)
    )


async def deactivate_user(user_id: uuid.UUID, *, actor_user_id: uuid.UUID) -> None:
    """Деактивация — одно действие, одна транзакция (spec 0033 §3.3, DoD #48):
    `users.status=deactivated`, все сессии revoked, все членства revoked, ключи
    подписи погашены (ADR-008 §8), непринятые приглашения уровней «Менеджер» и
    «Старший», выпущенные учёткой, отозваны (#970, `staff_invites.revoke_issued_invites`).

    Действует на ВСЮ платформу, не на один тенант: это право оператора платформы, а не
    отеля (ADR-008 §1, ревизия 23.12.2026, #162). Кабинет отеля зовёт
    `staff_removal.remove_from_hotel` — отзыв членства, а тело этой функции — только у
    последнего отеля учётки. Аудит — лог-событие с actor; таблица аудита — RBAC v1.
    """
    async with platform_session_scope() as session:
        counts = await deactivate_user_in(session, user_id)
    log_user_deactivated(user_id, actor_user_id, counts)


async def deactivate_user_in(session: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    """Тело `deactivate_user` в транзакции вызывающего — отключение из «Сотрудников»
    пишет строку журнала отеля тем же шагом (`staff_team.deactivate_member`, sec#30).
    Возвращает счётчики для `log_user_deactivated`: лог — после коммита."""
    user = await session.get(User, user_id)
    if user is None:
        raise AppError(
            code=ERR_AUTH_USER_NOT_FOUND,
            message=f"User {user_id} does not exist",
            status_code=404,
        )
    now = utc_now()
    user.status = UserStatus.DEACTIVATED
    sessions_revoked = 0
    for staff_session in await session.scalars(
        select(StaffSession).where(
            StaffSession.user_id == user_id, StaffSession.revoked_at.is_(None)
        )
    ):
        staff_session.revoked_at = now
        sessions_revoked += 1
    for membership in await session.scalars(
        select(TenantMembership).where(
            TenantMembership.user_id == user_id,
            TenantMembership.status == MembershipStatus.ACTIVE,
        )
    ):
        membership.status = MembershipStatus.REVOKED
    return {
        "sessions_revoked": sessions_revoked,
        "passkeys_revoked": await revoke_user_passkeys(
            session, user_id, PasskeyRevokeReason.DEACTIVATED
        ),
        "invites_revoked": await revoke_issued_invites(session, user_id),
    }


def log_user_deactivated(
    user_id: uuid.UUID, actor_user_id: uuid.UUID, counts: dict[str, int]
) -> None:
    logger.info(
        "staff.user_deactivated",
        user_id=str(user_id),
        actor_user_id=str(actor_user_id),
        **counts,
    )


async def load_staff_context(active: ActiveStaffUser, tenant_slug: str) -> StaffContext | None:
    """Активное членство пользователя в тенанте по slug → полный `StaffContext`.

    Единственный запрос «membership + tenant» кабинета: его зовут звено
    `TenantResolver` (`platform/auth.py`, кладёт результат в scope state) и
    фолбэк `require_role` (вызовы вне HTTP-конвейера — юниты, скрипты).
    Нет активного членства или slug не существует — None (неразличимы).

    Логин отеля читается здесь же, а не в `require_role`: на основном пути
    `require_role` берёт готовый контекст из scope state, и логин, заполненный
    только там, был бы пуст (ревью PR #445). Разбор — тем же способом, что у
    страницы «Сотрудники» (`staff_team`): логин чужого отеля не подходит.
    """
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(TenantMembership, Tenant)
                .join(Tenant, TenantMembership.tenant_id == Tenant.id)
                .where(
                    TenantMembership.user_id == active.user_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                    Tenant.slug == tenant_slug,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        membership, tenant = row
        external_ids = await session.scalars(
            select(UserIdentity.external_id).where(
                UserIdentity.user_id == active.user_id,
                UserIdentity.kind == UserIdentityKind.PASSWORD,
            )
        )
        login = next(
            (
                parsed[1]
                for parsed in map(parse_password_external_id, external_ids)
                if parsed is not None and parsed[0] == tenant.id
            ),
            None,
        )
    return StaffContext(
        session_id=active.session_id,
        user_id=active.user_id,
        display_name=active.display_name,
        is_platform_admin=active.is_platform_admin,
        tenant_id=tenant.id,
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        role_key=membership.role_key,
        service_keys=frozenset(membership.service_keys),
        login=login,
        session_locked=active.locked,
        session_locks_at=active.locks_at,
        ai_consents=AiRecipient.known(membership.ai_consents),
        sales_access=SalesAccess.from_marks(membership.sales_access),
        timesheet_access=None
        if active.is_platform_admin
        else TimesheetAccess.parse(membership.timesheet_access),
        reviews_access=membership.reviews_access,
        joined_at=membership.created_at,
    )


def _stashed_staff_context(request: Request, tenant_slug: str) -> StaffContext | None:
    """StaffContext из scope state, если его положило звено резолвера ЭТОГО
    запроса и slug совпадает (страница и резолвер видят один и тот же путь)."""
    state = request.scope.get("state")
    context = state.get(STAFF_CONTEXT_STATE_KEY) if isinstance(state, dict) else None
    if isinstance(context, StaffContext) and context.tenant_slug == tenant_slug:
        return context
    return None


def require_role(
    *roles: StaffRole, or_reception: bool = False
) -> Callable[[Request], Awaitable[StaffContext]]:
    """Канон авторизации страницы/действия кабинета (spec 0033 §3.2, §11 FOUNDATION).

    Фабрика FastAPI-зависимости: `Depends(require_role(StaffRole.MANAGER, ...))`.
    Каждый запрос заново: cookie → сессия (401 ERR-AUTH-002), slug из пути →
    активное членство с уровнем из `roles` (403 ERR-AUTH-003; «нет членства» и
    «не тот уровень» неразличимы — не подсказываем). `or_reception=True`
    пускает ещё сотрудника любого уровня со службой ресепшена (spec 0045 §2:
    ресепшен — служба, а не роль): так заселение и касса проверяются здесь же,
    одной точкой (P-12). Готовый StaffContext запроса
    берётся из scope state (его положило звено TenantResolver — те же проверки
    уже пройдены); фолбэк с полными запросами — для вызовов вне HTTP-конвейера.

    После авторизации — сверка с RLS-контекстом запроса (fail-closed 403,
    ревью PR #153): контекст ставит независимое звено цепочки резолверов, и
    при экзотическом запросе «SERVICE_TOKEN тенанта A + staff-cookie с
    членством в B» действие исполнилось бы под чужим контекстом БД. Проверка
    живёт здесь, а не в страницах: JSON-действия (PR D) — под той же защитой.

    `is_platform_admin` доступа НЕ даёт (ADR-008 §1): суперадмин проходит
    сюда своим членством, а два его права проверяет
    `staff_superadmin.require_superadmin` поверх этой зависимости. Отзыв
    членства/деактивация закрывают доступ следующим же запросом — сессия при
    этом гаснет только деактивацией.
    """
    allowed = frozenset(roles)
    if not allowed:
        raise ValueError("require_role needs at least one role")

    def permitted(context: StaffContext) -> bool:
        return context.role_key in allowed or (or_reception and context.is_reception)

    async def dependency(request: Request) -> StaffContext:
        tenant_slug = request.path_params.get(TENANT_SLUG_PATH_PARAM)
        if not isinstance(tenant_slug, str):
            # Ошибка программиста: маршрут кабинета обязан нести {tenant_slug}.
            raise RuntimeError("require_role used on a route without {tenant_slug}")
        context = _stashed_staff_context(request, tenant_slug)
        if context is None:
            token = request.cookies.get(STAFF_SESSION_COOKIE)
            active = await resolve_staff_session(token) if token else None
            if active is None:
                raise AppError(
                    code=ERR_AUTH_SESSION_INVALID,
                    message="Staff session is missing, invalid or expired",
                    status_code=401,
                )
            context = await load_staff_context(active, tenant_slug)
        if context is None or not permitted(context):
            logger.warning(
                "staff.role_denied",
                user_id=str(context.user_id) if context else None,
                tenant_slug=tenant_slug,
                required=sorted(role.value for role in allowed),
                or_reception=or_reception,
            )
            raise AppError(
                code=ERR_AUTH_FORBIDDEN,
                message="No active membership with a required role for this hotel",
                status_code=403,
            )
        if current_tenant_id_or_none() != context.tenant_id:
            logger.warning(
                "staff.tenant_context_mismatch",
                authorized_tenant_id=str(context.tenant_id),
                context_tenant_id=str(current_tenant_id_or_none() or ""),
                user_id=str(context.user_id),
            )
            raise AppError(
                code=ERR_AUTH_FORBIDDEN,
                message="Request tenant context does not match the authorized hotel",
                status_code=403,
            )
        return context

    return dependency


async def list_memberships(user_id: uuid.UUID) -> list[StaffMembership]:
    """Активные членства пользователя — `GET /staff/` по живой cookie: одно
    членство ведёт сразу в кабинет, список остаётся только старым учёткам с
    несколькими членствами (spec 0037 §3)."""
    async with platform_session_scope() as session:
        return await _load_active_memberships(session, user_id)


async def _load_active_memberships(
    session: AsyncSession, user_id: uuid.UUID
) -> list[StaffMembership]:
    rows = (
        await session.execute(
            select(TenantMembership, Tenant)
            .join(Tenant, TenantMembership.tenant_id == Tenant.id)
            .where(
                TenantMembership.user_id == user_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
            )
            .order_by(Tenant.slug)
        )
    ).all()
    return [
        StaffMembership(
            tenant_id=tenant.id,
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
            role_key=membership.role_key,
        )
        for membership, tenant in rows
    ]
