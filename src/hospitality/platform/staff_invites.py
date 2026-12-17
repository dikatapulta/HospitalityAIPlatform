"""Приглашения сотрудников (spec 0033 §3.4, spec 0037 §4, ADR-008 §1).

Инвайт — provisioning-артефакт, НЕ способ входа: одноразовая ссылка
`/staff/invite/{token}` (страница — `staff_portal/invites.py`), TTL из
настроек, в БД только SHA-256 токена. Логин сотрудника задаёт менеджер при
выпуске; по принятии ссылка ВСЕГДА создаёт нового User +
`UserIdentity(password)` с этим логином + `TenantMembership` (ревизия ADR-008
27.09.2026: без email узнать «того же человека из другого отеля» не по чему).
Истёкший, отозванный и использованный инвайты неразличимы для держателя
ссылки — один ответ ERR-AUTH-004 («попросите новое приглашение»).

Приглашение без логина (`login IS NULL`, выпущено до spec 0037 или старым
образом при откате) — мёртвое, как истёкшее: принять его нечем.

Тенантная граница (PR F): выпуск, показ и отзыв всегда идут с `tenant_id`
менеджера — id инвайта соседнего отеля не даёт ничего. Держателю ссылки
тенант не нужен: его определяет сам токен.

Должность и этап подписи записок (#1328) менеджер задаёт сразу в приглашении: при
принятии они переходят в членство, а должность (PII) в приглашении стирается. Такое
приглашение («место в записках», `carries_seat`) — с паролем того, кто выпускает, и строкой
журнала (sec#44): «обязательный» читает и решает записки, должность стоит на листе.

Уровень «Менеджер» (#970): выпуск пишет след (`staff_manager_grants`) и держит
потолок ожидающих (`ensure_manager_invite_room`); отключение и стирание учётки
гасят выпущенные ею приглашения уровней выше «Сотрудника» и приглашения с местом
в записках любого уровня (`revoke_issued_invites`).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Final

from pydantic import BaseModel
from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform import staff_invite_limit, staff_manager_grants
from hospitality.platform.events import SuperadminActionKind
from hospitality.platform.models import (
    MAX_MEMO_STAGE,
    StaffAction,
    StaffInvite,
    StaffRole,
    Tenant,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
)
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_credentials import (
    ERR_AUTH_LOGIN_INVALID,
    hash_password,
    password_external_id,
    require_login_format,
)
from hospitality.platform.staff_password_policy import load_hotel_words
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_INVITE_INVALID = "ERR-AUTH-004"
ERR_AUTH_MANAGER_INVITES_PENDING = "ERR-AUTH-020"

# Ожидающих приглашений уровня «Менеджер» в отеле разом (#970). Потолок — на этот
# уровень, а не на все: экзамен для всех сотрудников раздаёт сотни приглашений
# (spec 0072 §4), а менеджеров в отеле единицы.
MAX_PENDING_MANAGER_INVITES: Final = 10

# Уровни, приглашения которых гаснут с отключением выпустившего (#970). «Сотрудник»
# остаётся: иначе отключение менеджера, раздававшего логины пачкой, погасило бы
# сотни законных карточек. Его приглашение с местом в записках гаснет тоже (sec#44):
# пачкой их не раздают, а «обязательный» из ссылки читает и решает записки.
_REVOKED_WITH_ISSUER: Final = (StaffRole.MANAGER, StaffRole.SENIOR)


def carries_seat(job_title: str | None, memo_stage: int | None) -> bool:
    """Место в записках (sec#44): должность для листа или этап подписи — с ними человек
    из ссылки сразу получает записки или назван на листе. Приглашение с местом — пароль
    того, кто его выпускает или перевыпускает, и строка журнала."""
    return job_title is not None or memo_stage is not None


class StaffInviteGrant(BaseModel):
    """Итог создания инвайта. `invite_token` показывается ровно один раз
    (в БД — хэш); ссылку из него собирает страница «Сотрудники» (PR F).
    `login` — нормализованный (заглавными), как сотрудник будет входить."""

    invite_id: uuid.UUID
    invite_token: str
    login: str
    expires_at: datetime


class InviteAcceptResult(BaseModel):
    """Итог принятия инвайта: новая учётка, её логин и отель (для автовхода)."""

    user_id: uuid.UUID
    tenant_id: uuid.UUID
    role_key: StaffRole
    login: str


class PendingInviteView(BaseModel):
    """Ожидающая ссылка в списке «Сотрудники» (spec 0033 §7).

    Самого токена здесь нет и быть не может: в БД лежит только хэш, ссылка
    показывается ровно один раз при выпуске. Потерянная ссылка лечится
    «Новой ссылкой» (`staff_invite_reissue`), а не «показать ещё раз».
    """

    invite_id: uuid.UUID
    invited_name: str
    login: str
    role_key: StaffRole
    service_keys: list[str]
    expires_at: datetime
    # Должность и этап подписи будущего членства (#1328); None — не заданы.
    job_title: str | None = None
    memo_stage: int | None = None
    memo_stage_required: bool = False


def pending_view(invite: StaffInvite) -> PendingInviteView:
    """Строка списка «Сотрудники» — ожидающего и истёкшего приглашения одной сборкой."""
    return PendingInviteView(
        invite_id=invite.id,
        invited_name=invite.invited_name,
        login=invite.login or "",
        role_key=invite.role_key,
        service_keys=list(invite.service_keys),
        expires_at=invite.expires_at,
        job_title=invite.job_title,
        memo_stage=invite.memo_stage,
        memo_stage_required=invite.memo_stage_required,
    )


class InviteInvitation(BaseModel):
    """Что видит держатель ссылки до ввода пароля: куда, кем и под каким
    логином зовут; `tenant_slug` — код отеля для будущих входов (spec 0037 §4)."""

    tenant_name: str
    tenant_slug: str
    invited_name: str
    login: str
    role_key: StaffRole


def hash_invite_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _pending(now: datetime) -> ColumnElement[bool]:
    """Ожидающее приглашение: не принято, не истекло, не отозвано и с логином.

    Условие «живого» инвайта для показа, списка и проверки занятости логина:
    строка без логина (до spec 0037 или от старого образа при откате) мертва,
    как истёкшая, — код не полагается на то, что её отозвала миграция
    (spec 0037 §6). `accept_invite` проверяет то же условие в Python ПОСЛЕ
    FOR UPDATE, а не этим выражением в запросе: `now` обязан браться после
    блокировки, иначе отзыв, закоммиченный между вычислением `now` и снимком,
    проскакивает."""
    return and_(
        StaffInvite.accepted_at.is_(None),
        StaffInvite.revoked_at.is_(None),
        StaffInvite.expires_at > now,
        StaffInvite.login.is_not(None),
    )


async def taken_logins(
    session: AsyncSession, tenant_id: uuid.UUID, staff_logins: Collection[str]
) -> set[str]:
    """Какие из логинов заняты в отеле (spec 0037 §4): учёткой — в том числе
    отключённой, её логин не освобождается (§2), — или ожидающим приглашением.

    Единственное правило занятости: им пользуются выпуск приглашения — по одному
    и списком (`staff_invite_batch`, spec 0072 §4) — и CLI бутстрапа. Логины —
    уже нормализованные (`require_login_format`); два запроса на любой список."""
    if not staff_logins:
        return set()
    by_external_id = {password_external_id(tenant_id, login): login for login in staff_logins}
    identities = await session.scalars(
        select(UserIdentity.external_id).where(
            UserIdentity.kind == UserIdentityKind.PASSWORD,
            UserIdentity.external_id.in_(list(by_external_id)),
        )
    )
    taken = {by_external_id[external_id] for external_id in identities}
    invites = await session.scalars(
        select(StaffInvite.login).where(
            StaffInvite.tenant_id == tenant_id,
            StaffInvite.login.in_(list(staff_logins)),
            _pending(utc_now()),
        )
    )
    taken.update(login for login in invites if login is not None)
    return taken


async def is_login_taken(session: AsyncSession, tenant_id: uuid.UUID, staff_login: str) -> bool:
    """Занят ли один логин — `taken_logins` для списка из одного."""
    return bool(await taken_logins(session, tenant_id, (staff_login,)))


async def ensure_manager_invite_room(
    session: AsyncSession, tenant_id: uuid.UUID, role_key: StaffRole, *, amount: int = 1
) -> None:
    """Отказать ERR-AUTH-020 (409), если `amount` новых ожидающих приглашений уровня
    «Менеджер» не влезают под `MAX_PENDING_MANAGER_INVITES` (#970); другие уровни —
    без проверки. Счёт и запись не атомарны: два параллельных выпуска проскочат
    потолок на одно-два — тот же компромисс, что у `staff_invite_limit`."""
    if role_key is not StaffRole.MANAGER:
        return
    pending = await session.scalar(
        select(func.count())
        .select_from(StaffInvite)
        .where(
            StaffInvite.tenant_id == tenant_id,
            StaffInvite.role_key == StaffRole.MANAGER,
            _pending(utc_now()),
        )
    )
    if (pending or 0) + amount <= MAX_PENDING_MANAGER_INVITES:
        return
    logger.warning(
        "staff.manager_invites_pending_limit",
        tenant_id=str(tenant_id),
        pending=pending,
        requested=amount,
        limit=MAX_PENDING_MANAGER_INVITES,
    )
    raise AppError(
        code=ERR_AUTH_MANAGER_INVITES_PENDING,
        message="Too many pending manager invites in this hotel — revoke unused ones first",
        status_code=409,
    )


async def revoke_issued_invites(
    session: AsyncSession, user_id: uuid.UUID, *, tenant_id: uuid.UUID | None = None
) -> int:
    """Погасить непринятые приглашения уровней «Менеджер» и «Старший» и приглашения
    с местом в записках любого уровня (`carries_seat`, sec#44), выпущенные учёткой, —
    живые и истёкшие (#970); вернуть число. Зовут отключение
    (`staff_auth.deactivate_user`) и стирание (`staff_superadmin.erase_member`) в
    своей транзакции: иначе отключённый менеджер принимал бы ссылку, выпущенную себе
    перед отключением, и возвращался новой учёткой того же уровня. Отозванное как в
    `revoke_invite`: `revoked_at` и `expires_at` не позже «сейчас».

    `tenant_id` — только приглашения этого отеля: снятие уровня в одном отеле другие
    не трогает (sec#20). У таблицы нет RLS, поэтому фильтр явный; None — все отели,
    как у отключения и стирания, гасящих все членства."""
    now = utc_now()
    conditions = [
        StaffInvite.invited_by == user_id,
        or_(
            StaffInvite.role_key.in_(_REVOKED_WITH_ISSUER),
            StaffInvite.job_title.is_not(None),
            StaffInvite.memo_stage.is_not(None),
        ),
        StaffInvite.accepted_at.is_(None),
        StaffInvite.revoked_at.is_(None),
    ]
    if tenant_id is not None:
        conditions.append(StaffInvite.tenant_id == tenant_id)
    revoked = await session.scalars(
        update(StaffInvite)
        .where(*conditions)
        .values(revoked_at=now, expires_at=func.least(StaffInvite.expires_at, now))
        .returning(StaffInvite.id)
    )
    return len(revoked.all())


def new_invite(
    tenant_id: uuid.UUID,
    role_key: StaffRole,
    invited_name: str,
    staff_login: str,
    *,
    invited_by: uuid.UUID,
    service_keys: Sequence[str],
    job_title: str | None = None,
    memo_stage: int | None = None,
    memo_stage_required: bool = False,
) -> tuple[StaffInvite, str]:
    """Строка приглашения и её токен — одна сборка для выпуска по одному и списком.
    Токен уходит менеджеру один раз, в строке — только его хэш; срок — из настроек.
    Этап вне 1…9 отсекает схема кабинета, здесь — ещё раз, как инвариант
    (`staff_memo_stages`); «обязательный» без этапа не бывает."""
    if memo_stage is not None and not 1 <= memo_stage <= MAX_MEMO_STAGE:
        raise ValueError(f"memo stage must be 1..{MAX_MEMO_STAGE}")
    token = secrets.token_urlsafe(32)
    invite = StaffInvite(
        tenant_id=tenant_id,
        role_key=role_key,
        service_keys=list(service_keys),
        invited_name=invited_name,
        login=staff_login,
        job_title=job_title,
        memo_stage=memo_stage,
        memo_stage_required=memo_stage_required and memo_stage is not None,
        token_hash=hash_invite_token(token),
        invited_by=invited_by,
        expires_at=utc_now() + timedelta(hours=get_settings().staff_invite_ttl_hours),
    )
    return invite, token


def invalid_invite() -> AppError:
    # Не найден / истёк / отозван / использован — намеренно один ответ:
    # держателю ссылки не сообщается, какая именно судьба у инвайта.
    return AppError(
        code=ERR_AUTH_INVITE_INVALID,
        message="Invite is invalid, expired or already used — ask for a new one",
        status_code=410,
    )


async def create_invite(
    tenant_id: uuid.UUID,
    role_key: StaffRole,
    invited_name: str,
    staff_login: str,
    *,
    invited_by: uuid.UUID,
    service_keys: Sequence[str] = (),
    job_title: str | None = None,
    memo_stage: int | None = None,
    memo_stage_required: bool = False,
    actor: StaffActor | None = None,
) -> StaffInviteGrant:
    """Выпустить одноразовую ссылку-приглашение (spec 0033 §3.4, spec 0037 §4).

    `service_keys` — службы будущего членства, уже приведённые
    `staff_services.normalize_service_keys` по категориям отеля (их знает
    вызывающий: ядро модуль requests не импортирует); при принятии переходят
    в членство как есть (spec 0045 §6). Должность и этап подписи записок (#1328) —
    тоже: их правила у `staff_job_titles` и `staff_memo_stages`, раздел записок
    проверяет кабинет.

    Логин проверяется при выпуске: формат и свобода в отеле — среди учёток
    (включая отключённых: их логин остаётся занятым, spec 0037 §2) **и** среди
    ожидающих приглашений. Не тот формат — ERR-AUTH-012 (422), занят — тот же
    код с 409: страница различает их по статусу и пишет свой текст у поля.
    Гонку двух менеджеров с одним логином здесь не закрыть — её ловит UNIQUE
    идентичности при принятии (`accept_invite` → ERR-AUTH-004).

    Повторное приглашение того же человека — новая ссылка; старую менеджер
    гасит `revoke_invite` из списка ожидающих (страница «Сотрудники»
    показывает и то и другое) — до отзыва её логин занят.

    Выпуск под лимитом по (tenant, менеджер) — ERR-AUTH-019
    (`staff_invite_limit`, общий с выпуском списком и «Новой ссылкой»).

    Уровень «Менеджер» (#970) — под потолком ожидающих (ERR-AUTH-020) и со следом:
    строка журнала от `actor` (личность кабинета; None — путь без личности, строки
    нет) и уведомление основателю, в той же транзакции. Поэтому сессия — в контексте
    тенанта: таблицы приглашений вне RLS, журнал — под ней. Приглашение другого уровня
    с местом в записках — строка «Приглашение с этапом или должностью», без места —
    «Приглашение сотрудника» (sec#44).
    """
    staff_login = require_login_format(staff_login)
    await staff_invite_limit.ensure_invite_budget(tenant_id, invited_by)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            if await is_login_taken(session, tenant_id, staff_login):
                raise AppError(
                    code=ERR_AUTH_LOGIN_INVALID,
                    message="This login is already taken in this hotel",
                    status_code=409,
                )
            await ensure_manager_invite_room(session, tenant_id, role_key)
            invite, token = new_invite(
                tenant_id,
                role_key,
                invited_name,
                staff_login,
                invited_by=invited_by,
                service_keys=service_keys,
                job_title=job_title,
                memo_stage=memo_stage,
                memo_stage_required=memo_stage_required,
            )
            session.add(invite)
            await session.flush()
            if role_key is StaffRole.MANAGER:
                await staff_manager_grants.record_manager_grant(
                    session,
                    SuperadminActionKind.MANAGER_INVITE_ISSUED,
                    actor_user_id=invited_by,
                    actor=actor,
                )
            elif actor is not None:
                seat = carries_seat(job_title, memo_stage)
                action = StaffAction.SEAT_INVITE_ISSUED if seat else StaffAction.STAFF_INVITE_ISSUED
                record_staff_action(session, actor, StaffActionRecord(action=action))
    await staff_invite_limit.record_invites_issued(tenant_id, invited_by)
    logger.info(
        "staff.invite_created",
        invite_id=str(invite.id),
        tenant_id=str(tenant_id),
        role_key=role_key.value,
        service_keys=list(service_keys),
        job_title_filled=job_title is not None,
        memo_stage=invite.memo_stage,
        invited_by=str(invited_by),
    )
    return StaffInviteGrant(
        invite_id=invite.id, invite_token=token, login=staff_login, expires_at=invite.expires_at
    )


async def accepted_at_by_user(
    session: AsyncSession, tenant_id: uuid.UUID, user_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, datetime]:
    """Когда учётки этого отеля приняли приглашение — для строки «Сотрудников» (#1135).

    Карточка приглашения — пропуск на предъявителя: принимает её первый, кто
    отсканировал. Время принятия у строки сотрудника — то, по чему менеджер
    сверяет, что вошёл тот, кому карточку дали. Учётки без приглашения
    (бутстрап, суперадмин) в ответе нет."""
    if not user_ids:
        return {}
    rows = await session.execute(
        select(StaffInvite.accepted_user_id, func.max(StaffInvite.accepted_at))
        .where(
            StaffInvite.tenant_id == tenant_id,
            StaffInvite.accepted_user_id.in_(user_ids),
            StaffInvite.accepted_at.is_not(None),
        )
        .group_by(StaffInvite.accepted_user_id)
    )
    return {
        user_id: moment for user_id, moment in rows if user_id is not None and moment is not None
    }


async def list_pending_invites(tenant_id: uuid.UUID) -> list[PendingInviteView]:
    """Ожидающие приглашения тенанта — не принятые, не истёкшие, не отозванные
    (spec 0033 §7). Истёкшие недавно список «Сотрудников» показывает отдельно,
    с «Новой ссылкой» (`staff_invite_reissue.list_expired_invites`, #944)."""
    async with platform_session_scope() as session:
        invites = await session.scalars(
            select(StaffInvite)
            .where(StaffInvite.tenant_id == tenant_id, _pending(utc_now()))
            .order_by(StaffInvite.created_at.desc())
        )
        return [pending_view(invite) for invite in invites]


async def describe_invite(token: str) -> InviteInvitation | None:
    """Куда и кем зовёт ссылка — для страницы принятия (spec 0033 §3.4).

    Только чтение: невалидный, истёкший, отозванный, уже принятый инвайт и
    инвайт без логина дают одинаковый None (страница показывает «попросите
    новое приглашение»).
    Тенант держателю ссылки не сообщается заранее — он и есть содержимое
    инвайта, а секрет здесь сам токен.
    """
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(StaffInvite, Tenant)
                .join(Tenant, StaffInvite.tenant_id == Tenant.id)
                .where(StaffInvite.token_hash == hash_invite_token(token), _pending(utc_now()))
            )
        ).one_or_none()
    if row is None:
        return None
    invite, tenant = row
    return InviteInvitation(
        tenant_name=tenant.name,
        tenant_slug=tenant.slug,
        invited_name=invite.invited_name,
        login=invite.login or "",
        role_key=invite.role_key,
    )


async def revoke_invite(
    invite_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    actor: StaffActor | None = None,
) -> None:
    """Отозвать инвайт — живой или истёкший («Убрать», #944): `revoked_at = now`
    и, у живого, `expires_at = now` — так его видит мёртвым и старый образ при
    откате. Идемпотентно; уже принятый инвайт гасить нечего — ERR-AUTH-004
    (membership отзывается деактивацией, не инвайтом).

    `tenant_id` — граница менеджера (PR F): чужой инвайт неотличим от
    несуществующего, тем же ERR-AUTH-004.

    FOR UPDATE — сериализация с конкурентным `accept_invite` (блокер ревью
    PR #148): отзыв не должен «не успеть» между проверкой и принятием.

    Первый отзыв — строка журнала «Отозвано приглашение» от `actor` той же транзакцией
    (sec#44): тихий отказ во входе новому сотруднику отель должен видеть. Поэтому сессия —
    в контексте отеля, как у `create_invite`."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            invite = await session.get(StaffInvite, invite_id, with_for_update=True)
            if invite is None or invite.tenant_id != tenant_id or invite.accepted_at is not None:
                raise invalid_invite()
            now = utc_now()
            if invite.revoked_at is None:
                invite.revoked_at = now
                if actor is not None:
                    record_staff_action(
                        session, actor, StaffActionRecord(action=StaffAction.INVITE_REVOKED)
                    )
            if invite.expires_at > now:
                invite.expires_at = now
    logger.info("staff.invite_revoked", invite_id=str(invite_id), actor_user_id=str(actor_user_id))


async def accept_invite(token: str, *, password: str) -> InviteAcceptResult:
    """Принять инвайт: пароль → новый User + идентичность с логином + membership.

    Одна транзакция; инвайт берётся FOR UPDATE — конкурентное двойное принятие
    одного токена сериализуется, проигравший видит `accepted_at` и получает
    ERR-AUTH-004 (блокер ревью PR #148: одноразовость — свойство БД, не гонки).

    Принятие ВСЕГДА заводит нового User (spec 0037 §4): чужой пароль здесь не
    проверяется, поэтому ни rate-limit, ни оракула учёток у этой двери нет.
    Логин, занятый между выпуском и принятием (гонка двух менеджеров), ловит
    UNIQUE `(kind, external_id)` — тот же ERR-AUTH-004 «попросите новое
    приглашение»: учётка не создаётся, а инвайт гасится (`expires_at = now`) —
    принять его уже нечем, и в «Ожидают принятия» он не должен висеть живым.
    Вставка идёт в SAVEPOINT, чтобы гашение пережило откат вставки.

    Политику пароля (ERR-AUTH-007, ERR-AUTH-016) проверяет `hash_password`
    по логину и имени из той же ссылки, что показана её держателю
    (`describe_invite`), и по словам её отеля (`load_hotel_words`, #967); argon2 —
    до FOR UPDATE, чтобы не держать блокировку инвайта десятки миллисекунд.
    Ссылку FOR UPDATE проверяет заново.

    Должность и этап подписи из приглашения (#1328) переходят в членство с теми же
    событиями лога, что ручная установка в «Сотрудниках» (`staff_job_titles`,
    `staff_memo_stages`; импортировать их отсюда — круг через `staff_auth`), от имени
    выпустившего; должность в приглашении стирается — второй копии PII не остаётся.
    """
    invitation = await describe_invite(token)
    if invitation is None:
        raise invalid_invite()
    secret_hash = await hash_password(
        password,
        personal=(invitation.login, invitation.invited_name),
        hotel=await load_hotel_words(invitation.tenant_slug),
    )
    async with platform_session_scope() as session:
        invite = await session.scalar(
            select(StaffInvite)
            .where(StaffInvite.token_hash == hash_invite_token(token))
            .with_for_update()
        )
        now = utc_now()
        if (
            invite is None
            or invite.accepted_at is not None
            or invite.revoked_at is not None
            or invite.expires_at <= now
            or invite.login is None
        ):
            raise invalid_invite()
        invite_id, tenant_id, role_key = invite.id, invite.tenant_id, invite.role_key
        service_keys = list(invite.service_keys)
        staff_login, invited_by = invite.login, invite.invited_by
        job_title, memo_stage = invite.job_title, invite.memo_stage
        memo_stage_required = invite.memo_stage_required
        try:
            async with session.begin_nested():
                user = User(display_name=invite.invited_name)
                session.add(user)
                await session.flush()
                session.add(
                    UserIdentity(
                        user_id=user.id,
                        kind=UserIdentityKind.PASSWORD,
                        external_id=password_external_id(tenant_id, staff_login),
                        secret_hash=secret_hash,
                    )
                )
                session.add(
                    TenantMembership(
                        user_id=user.id,
                        tenant_id=tenant_id,
                        role_key=role_key,
                        service_keys=service_keys,
                        invited_by=invited_by,
                        job_title=job_title,
                        memo_stage=memo_stage,
                        memo_stage_required=memo_stage_required,
                    )
                )
                await session.flush()
        except IntegrityError:
            await session.execute(
                update(StaffInvite).where(StaffInvite.id == invite_id).values(expires_at=now)
            )
            login_taken = True
        else:
            login_taken = False
            invite.accepted_at = now
            invite.accepted_user_id = user.id
            invite.job_title = None
    if login_taken:
        logger.warning(
            "staff.invite_rejected",
            invite_id=str(invite_id),
            tenant_id=str(tenant_id),
            reason="login_taken",
        )
        raise invalid_invite()
    logger.info(
        "staff.invite_accepted",
        invite_id=str(invite_id),
        user_id=str(user.id),
        tenant_id=str(tenant_id),
        role_key=role_key.value,
    )
    if job_title is not None:
        logger.info(
            "staff.member_job_title_changed",
            user_id=str(user.id),
            tenant_id=str(tenant_id),
            filled=True,
            actor_user_id=str(invited_by),
        )
    if memo_stage is not None:
        logger.info(
            "staff.member_memo_stage_changed",
            user_id=str(user.id),
            tenant_id=str(tenant_id),
            stage=memo_stage,
            required=memo_stage_required,
            actor_user_id=str(invited_by),
        )
    return InviteAcceptResult(
        user_id=user.id,
        tenant_id=tenant_id,
        role_key=role_key,
        login=staff_login,
    )
