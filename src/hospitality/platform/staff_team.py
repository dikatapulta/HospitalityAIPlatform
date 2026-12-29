"""Команда тенанта: список, уровень и службы, отметки согласия на ИИ, отключение, сброс
подписи (spec 0033 §7, spec 0082 §2.2). Смена с личностью кабинета — со строкой журнала
изменений той же транзакцией (sec#30, sec#44).

Выделено из `staff_auth.py` (R-3, тот же довод, что у `staff_credentials.py`
на ревью PR #153): там — вход и авторизация запроса, здесь — управление
составом, которым пользуется страница «Сотрудники» кабинета.

Все операции ТЕНАНТНО-СКОУПНЫЕ: менеджер отеля видит и меняет только членства
своего тенанта, id сотрудника чужого отеля не даёт ничего (ERR-AUTH-008) —
`require_role` доказывает роль в тенанте, а не право на конкретного человека.
Отключение — тоже: оно убирает из этого отеля, а учётку целиком отключает, только
когда это её последний отель (`staff_removal`, ADR-008 §1, ревизия 23.12.2026, #162).

Таблицы — платформенные, вне RLS (ADR-008 §6): единственный доступ к ним —
через этот модуль и `staff_auth`/`staff_invites` (граница R-5).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Sequence
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform import staff_manager_grants
from hospitality.platform.events import SuperadminActionKind
from hospitality.platform.models import (
    MAX_DISPLAY_NAME_CHARS,
    AiRecipient,
    BudgetAccess,
    MembershipStatus,
    StaffRole,
    StaffSession,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.sales_access import SalesAccess
from hospitality.platform.staff_actions import (
    StaffAction,
    StaffActionRecord,
    StaffActor,
    record_staff_action,
)
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_credentials import parse_password_external_id
from hospitality.platform.staff_invites import accepted_at_by_user, revoke_issued_invites
from hospitality.platform.staff_passkeys import (
    PasskeyRevokeReason,
    confirmation_refused,
    revoke_user_passkeys,
)
from hospitality.platform.staff_removal import lock_account, log_hotel_removal, remove_from_hotel
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_SELF_ACTION = "ERR-AUTH-011"
# Учётку суперадмина из кабинета не меняет никто (spec 0044 §2): код здесь, а
# не в `staff_superadmin`, — его проверяют и смена роли, и отключение.
ERR_AUTH_SUPERADMIN_TARGET = "ERR-AUTH-013"

# «Было → стало» строк журнала об уровне и службах, о согласиях на ИИ (sec#44) — словами
# кабинета: названий уровней и служб отеля ядро не знает (R-5). Без подписи — ключи как есть.
AccessLabel = Callable[[StaffRole, Sequence[str]], str]
ConsentsLabel = Callable[[Sequence[str]], str]


def _keys_access_label(role: StaffRole, service_keys: Sequence[str]) -> str:
    return f"{role.value} ({', '.join(service_keys)})" if service_keys else role.value


def _keys_consents_label(recipients: Sequence[str]) -> str:
    return ", ".join(recipients) or "—"


def _fit(text: str) -> str:
    """Подпись — в колонку журнала (255 знаков): у отеля бывает много служб с длинными
    названиями, и длинная строка не должна отказывать самой смене."""
    return text if len(text) <= MAX_DISPLAY_NAME_CHARS else text[: MAX_DISPLAY_NAME_CHARS - 1] + "…"


class TenantMemberView(BaseModel):
    """Строка списка «Сотрудники» (spec 0033 §7).

    Статус — две независимые величины: членство в этом отеле
    (`membership_status`) и учётка на платформе (`user_status`). Отключение
    последнего отеля учётки гасит обе, а сотрудника, которого держит другой отель, —
    только первую (`staff_removal`, #162): страница показывает их одной подписью.
    `login` — логин в ЭТОМ отеле; None — учётка без логина (старая, до spec
    0037, или заведённая старым образом при откате): её отключают и
    приглашают заново. `display_name` и `login` — PII (docs/PII_REGISTRY.md):
    в логи не пишутся. `is_platform_admin` — строка суперадмина (spec 0044
    §2): видна всем, кнопок у неё нет ни у кого.
    """

    user_id: uuid.UUID
    display_name: str
    login: str | None
    is_platform_admin: bool = False
    role_key: StaffRole
    service_keys: list[str] = []
    # Отметки согласия на ИИ-разделы (spec 0082 §2.2) — галочки строки.
    ai_consents: frozenset[AiRecipient] = frozenset()
    # Хранитель архива служебных записок (spec 0088 §3, `staff_memo_archive`).
    memo_archive_keeper: bool = False
    # Отметка доступа к табелю (spec 0096 §8, `staff_timesheet_access`); None — нет.
    timesheet_access: TimesheetAccess | None = None
    # Отметка доступа к бюджетам подразделений (spec 0093 §6, `staff_budget_access`).
    budget_access: BudgetAccess | None = None
    # Отметка доступа к «Продажам» (spec 0098 §9, `staff_sales_access`); пустая — раздела нет.
    sales_access: SalesAccess = SalesAccess()
    # Отметка доступа к «Ответам на отзывы» (spec 0111 §4, `staff_reviews_access`).
    reviews_access: bool = False
    membership_status: MembershipStatus
    user_status: UserStatus
    last_active_at: datetime | None
    # Когда принято приглашение, по которому заведена учётка (#1135); None — без него.
    invite_accepted_at: datetime | None = None
    # Должность для печати записок (spec 0077 §5.1, `staff_job_titles`); None — не указана.
    job_title: str | None = None
    # Этап подписи записок (spec 0077 §3, `staff_memo_stages`); None — без этапа.
    memo_stage: int | None = None
    memo_stage_required: bool = False
    # Отметка «Руководство» (spec 0077 §6, #1394); действует только у `senior`.
    memo_leadership: bool = False
    # Начало членства в этом отеле — как `StaffContext.joined_at` (spec 0118 §5).
    joined_at: datetime | None = None


def _member_not_found(user_id: uuid.UUID) -> AppError:
    # «Нет такого пользователя» и «он не в моём отеле» — один ответ: id чужого
    # отеля не должен подтверждаться менеджеру соседнего тенанта.
    return AppError(
        code=ERR_AUTH_USER_NOT_FOUND,
        message=f"User {user_id} is not an active member of this hotel",
        status_code=404,
    )


def _forbid_self_action(user_id: uuid.UUID, actor_user_id: uuid.UUID) -> None:
    """Менеджер не меняет роль и не отключает сам себя (ERR-AUTH-011).

    Защита от самоблокировки: снять с себя роль `manager` или отключить свою
    учётку — потерять кабинет отеля без пути назад (реактивации нет,
    ERR-AUTH-005; сброс пароля — только у суперадмина, spec 0044). Свой
    доступ закрывают через другого менеджера или CLI бутстрапа.

    Путей смены роли два, и оба здесь — смена роли и отключение на странице
    «Сотрудники». Третьего больше нет: принятие приглашения всегда заводит
    нового User и чужое членство не трогает (spec 0037 §4). Тот же отказ —
    «Сбросить подпись» себе (spec 0077 §4): своё отвязывают с паролем.
    """
    if user_id == actor_user_id:
        raise AppError(
            code=ERR_AUTH_SELF_ACTION,
            message="A manager cannot change the role of or deactivate their own account",
            status_code=409,
        )


async def _forbid_superadmin_target(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Учётку суперадмина из кабинета не меняют (ERR-AUTH-013, spec 0044 §2):
    иначе менеджер отеля мог бы снять с оператора роль или отключить его."""
    if await session.scalar(select(User.is_platform_admin).where(User.id == user_id)):
        raise AppError(
            code=ERR_AUTH_SUPERADMIN_TARGET,
            message="The superadmin account is changed only by a server command",
            status_code=409,
        )


async def list_tenant_members(tenant_id: uuid.UUID) -> list[TenantMemberView]:
    """Все членства тенанта — активные и отозванные (spec 0033 §7), кроме
    стёртых суперадмином (spec 0044 §5).

    Отозванные не прячутся: «почему Айгуль не видит заявки» — первый вопрос
    менеджера, и ответ должен быть на той же странице. Стёртые только в этом отеле
    (`tenant_memberships.erased_at`, #162) прячутся, как стёртые целиком. «Активность» —
    последнее использование не отозванной сессии кабинета (`staff_sessions.
    last_used_at`, обновляется не чаще раза в несколько минут); истёкшая
    сессия тоже считается: менеджеру важно, когда человек заходил, а не жив ли
    его вход. Сессий нет — None («не заходил»). Логин — из идентичности этого отеля (spec 0037 §5).
    Порядок: активные выше, внутри — по имени.
    """
    async with platform_session_scope() as session:
        rows = (
            await session.execute(
                select(TenantMembership, User)
                .join(User, TenantMembership.user_id == User.id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.erased_at.is_(None),
                    User.status != UserStatus.ERASED,
                )
            )
        ).all()
        last_active: dict[uuid.UUID, datetime] = {}
        logins: dict[uuid.UUID, str] = {}
        user_ids = [user.id for _, user in rows]
        invite_accepted = await accepted_at_by_user(session, tenant_id, user_ids)
        if rows:
            for user_id, external_id in await session.execute(
                select(UserIdentity.user_id, UserIdentity.external_id).where(
                    UserIdentity.kind == UserIdentityKind.PASSWORD,
                    UserIdentity.user_id.in_(user_ids),
                )
            ):
                parsed = parse_password_external_id(external_id)
                if parsed is not None and parsed[0] == tenant_id:
                    logins[user_id] = parsed[1]
            last_active = {
                user_id: moment
                for user_id, moment in await session.execute(
                    select(StaffSession.user_id, func.max(StaffSession.last_used_at))
                    .where(
                        StaffSession.user_id.in_(user_ids),
                        StaffSession.revoked_at.is_(None),
                    )
                    .group_by(StaffSession.user_id)
                )
            }
    members = [
        TenantMemberView(
            user_id=user.id,
            display_name=user.display_name,
            login=logins.get(user.id),
            is_platform_admin=user.is_platform_admin,
            role_key=membership.role_key,
            service_keys=list(membership.service_keys),
            ai_consents=AiRecipient.known(membership.ai_consents),
            memo_archive_keeper=membership.memo_archive_keeper,
            timesheet_access=TimesheetAccess.parse(membership.timesheet_access),
            budget_access=membership.budget_access,
            sales_access=SalesAccess.from_marks(membership.sales_access),
            reviews_access=membership.reviews_access,
            membership_status=membership.status,
            user_status=user.status,
            last_active_at=last_active.get(user.id),
            invite_accepted_at=invite_accepted.get(user.id),
            job_title=membership.job_title,
            memo_stage=membership.memo_stage,
            memo_stage_required=membership.memo_stage_required,
            memo_leadership=membership.memo_leadership,
            joined_at=membership.created_at,
        )
        for membership, user in rows
    ]
    members.sort(
        key=lambda member: (
            member.membership_status is not MembershipStatus.ACTIVE,
            member.display_name.lower(),
        )
    )
    return members


async def staffed_service_keys(tenant_id: uuid.UUID) -> frozenset[str]:
    """Службы отеля, у которых есть хотя бы один активный сотрудник (spec 0045 §4).

    Заявку службы без единого такого сотрудника звать некому, и лестница
    поднимает её сразу на третью ступень — к ресепшену и менеджеру. «Активный» —
    живое членство и не отключённая учётка, а не «сейчас на смене»: смену по
    сессиям угадывать эвристикой (вкладка в кармане выглядит «на смене»).
    """
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(TenantMembership.service_keys)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
        return frozenset(key for keys in rows for key in keys)


async def active_service_member_ids(tenant_id: uuid.UUID, service_key: str) -> frozenset[uuid.UUID]:
    """Активные сотрудники отеля с этой службой — тем же условием, что
    `staffed_service_keys`: раздача этажей действует только для них (spec 0053 §4)."""
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(TenantMembership.user_id)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
                TenantMembership.service_keys.contains([service_key]),
            )
        )
        return frozenset(rows)


async def change_member_access(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    role_key: StaffRole,
    *,
    service_keys: Sequence[str],
    actor_user_id: uuid.UUID,
    actor: StaffActor | None = None,
    password_confirmed: bool = False,
    access_label: AccessLabel = _keys_access_label,
) -> None:
    """Сменить уровень и службы сотрудника в ЭТОМ отеле (spec 0033 §7, spec 0045 §6).

    Обе настройки живут на членстве (ADR-008 §1) и меняются вместе, одной
    формой: службы без уровня не имеют смысла (у менеджера их нет). Смена в
    одном отеле не трогает членства в других. `service_keys` уже приведены
    `staff_services.normalize_service_keys` по категориям отеля. Идемпотентна:
    то же самое — не операция. Действует со следующего запроса сотрудника
    (`require_role` читает членство каждый раз) — сессию гасить не нужно.

    Подъём до «Менеджера» — новый менеджер отеля (#970): строка журнала от `actor`
    и уведомление основателю в той же транзакции (`staff_manager_grants`). Снятие
    с «Менеджера» гасит непринятые приглашения «Менеджер» и «Старший», выпущенные
    учёткой в этом отеле, — как отключение (`staff_invites.revoke_issued_invites`).

    Снятие с «Менеджера» — только с паролем того, кто действует (sec#30): иначе
    незапертая сессия менеджера снимала бы других менеджеров. Пароль проверяет
    HTTP-действие (`password_confirmed`), а прежний уровень читается здесь, в
    транзакции смены, — чтение до неё гонялось бы с соседней сменой. Без пароля —
    ERR-AUTH-017 и ничего не меняется; плюс строка журнала «Снят менеджер» от `actor`.

    Смена ниже «Менеджера» (уровень staff↔senior, службы) пароля не спрашивает, но пишет
    строку «Изменены уровень и службы» от `actor` (sec#44): чья — `subject_user_id`, было
    и стало — `access_label`.
    """
    _forbid_self_action(user_id, actor_user_id)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            membership = await session.scalar(
                select(TenantMembership).where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
            if membership is None:
                raise _member_not_found(user_id)
            await _forbid_superadmin_target(session, user_id)
            previous_role, previous_services = membership.role_key, list(membership.service_keys)
            if previous_role is role_key and previous_services == list(service_keys):
                return
            lowered = previous_role is StaffRole.MANAGER and role_key is not StaffRole.MANAGER
            if lowered and not password_confirmed:
                raise confirmation_refused("password")
            membership.role_key = role_key
            membership.service_keys = list(service_keys)
            invites_revoked = 0
            if lowered:
                invites_revoked = await revoke_issued_invites(session, user_id, tenant_id=tenant_id)
                if actor is not None:
                    record_staff_action(
                        session, actor, StaffActionRecord(action=StaffAction.MANAGER_ROLE_REMOVED)
                    )
            raised = role_key is StaffRole.MANAGER and previous_role is not StaffRole.MANAGER
            if raised:
                await staff_manager_grants.record_manager_grant(
                    session,
                    SuperadminActionKind.MEMBER_MADE_MANAGER,
                    actor_user_id=actor_user_id,
                    actor=actor,
                    target_user_id=user_id,
                    target_role=previous_role,
                )
            elif not lowered and actor is not None:
                record_staff_action(
                    session,
                    actor,
                    StaffActionRecord(
                        action=StaffAction.MEMBER_ACCESS_CHANGED,
                        subject_user_id=user_id,
                        subject_name=_fit(access_label(previous_role, previous_services)),
                        subject_name_to=_fit(access_label(role_key, service_keys)),
                    ),
                )
    logger.info(
        "staff.member_access_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        previous_role=previous_role.value,
        role_key=role_key.value,
        previous_service_keys=previous_services,
        service_keys=list(service_keys),
        invites_revoked=invites_revoked,
        actor_user_id=str(actor_user_id),
    )


async def set_member_ai_consents(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    recipients: Collection[AiRecipient],
    *,
    actor_user_id: uuid.UUID,
    kept: Collection[AiRecipient] = (),
    actor: StaffActor | None = None,
    consents_label: ConsentsLabel = _keys_consents_label,
) -> None:
    """Отметки согласия сотрудника на ИИ-разделы в ЭТОМ отеле — полным набором (spec 0082 §2.2).

    `kept` — получатели, чьих галочек у отеля сейчас нет (раздел выключен): их прежние
    отметки набор не снимает, иначе клик по соседней галочке молча стирал бы бумагу.
    Отметка — факт подписанной бумаги, а не право: себе ставить можно, самоблокировки нет.
    Суперадмину — нет (ERR-AUTH-013): его разделы отметку не спрашивают. Идемпотентна;
    действует со следующего запроса сотрудника, как смена уровня. Данные раздела снятие
    не удаляет — рунбук subject-requests-staff §5.

    Смена — строка журнала «Изменены согласия на ИИ» от `actor` той же транзакцией (sec#44):
    отметка открывает передачу текстов сотрудника получателю, и отель должен видеть, кто её
    поставил. Сессия — в контексте отеля: журнал под RLS (как у `reset_member_passkeys`).
    """
    kept_values = {recipient.value for recipient in kept}
    with tenant_context(tenant_id):
        async with session_scope() as session:
            membership = await session.scalar(
                select(TenantMembership).where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
            if membership is None:
                raise _member_not_found(user_id)
            await _forbid_superadmin_target(session, user_id)
            previous = sorted(membership.ai_consents)
            wanted = sorted(
                {recipient.value for recipient in recipients}
                | {value for value in previous if value in kept_values}
            )
            if previous == wanted:
                return
            membership.ai_consents = wanted
            if actor is not None:
                record_staff_action(
                    session,
                    actor,
                    StaffActionRecord(
                        action=StaffAction.MEMBER_AI_CONSENTS_CHANGED,
                        subject_user_id=user_id,
                        subject_name=_fit(consents_label(previous)),
                        subject_name_to=_fit(consents_label(wanted)),
                    ),
                )
    logger.info(
        "staff.member_ai_consents_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        previous_ai_consents=previous,
        ai_consents=wanted,
        actor_user_id=str(actor_user_id),
    )


async def deactivate_member(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    *,
    actor_user_id: uuid.UUID,
    actor: StaffActor | None = None,
) -> None:
    """Отключить сотрудника из кабинета отеля (spec 0033 §3.3/§7) — убрать из ЭТОГО отеля.

    Отключить можно только состоящего в этом отеле. Дальше `staff_removal.remove_from_hotel`:
    членство здесь отозвано, логин этого отеля больше не входит; последний отель учётки —
    учётка отключена целиком (`staff_auth.deactivate_user_in`: сессии, все членства), а
    сотрудника, которого держит другой отель, там ничего не меняется (#162). Доступ сюда
    закрыт следующим же запросом. Одна транзакция в сессии отеля: в ней же строка журнала
    «Отключён сотрудник» от `actor` (sec#30) — журнал тенантный, а платформенные таблицы вне
    RLS пишутся в этой сессии так же. Пароль того, кто отключает, спрашивает HTTP-действие
    до вызова.
    """
    _forbid_self_action(user_id, actor_user_id)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            await lock_account(session, user_id)
            membership = await session.scalar(
                select(TenantMembership).where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
            if membership is None:
                raise _member_not_found(user_id)
            await _forbid_superadmin_target(session, user_id)
            removal = await remove_from_hotel(session, membership, utc_now())
            if actor is not None:
                record_staff_action(
                    session, actor, StaffActionRecord(action=StaffAction.MEMBER_DEACTIVATED)
                )
    log_hotel_removal(user_id, tenant_id, actor_user_id, removal)


async def reset_member_passkeys(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    *,
    actor_user_id: uuid.UUID,
    actor: StaffActor | None = None,
) -> int:
    """«Сбросить подпись» (spec 0077 §4): погасить ключи подписи сотрудника этого отеля.

    Телефон потерян — менеджер гасит все ключи учётки; подписывать сотрудник
    дальше может паролем, пока не привяжет новое устройство. Ключ принадлежит
    User (ADR-008 §8), поэтому гаснет везде. Образец подписи сбрасывает модуль
    записок тем же действием страницы. Себе — нельзя (ERR-AUTH-011, RBAC.md): свои
    устройства сотрудник отвязывает сам в «Моей подписи» с паролем, а сброс без пароля
    за чужой незапертой сессией гасил бы ключи и образец менеджера (sec#35). Пароль того,
    кто сбрасывает, спрашивает HTTP-действие (sec#44); здесь — строка журнала «Сброшена
    подпись» от `actor` той же транзакцией, в сессии отеля, как у отключения."""
    _forbid_self_action(user_id, actor_user_id)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            membership_exists = await session.scalar(
                select(TenantMembership.id).where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
            if membership_exists is None:
                raise _member_not_found(user_id)
            await _forbid_superadmin_target(session, user_id)
            revoked = await revoke_user_passkeys(session, user_id, PasskeyRevokeReason.MANAGER)
            if actor is not None:
                record_staff_action(
                    session,
                    actor,
                    StaffActionRecord(
                        action=StaffAction.MEMBER_SIGNATURE_RESET, subject_user_id=user_id
                    ),
                )
    logger.info(
        "staff.member_passkeys_reset",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        actor_user_id=str(actor_user_id),
        passkeys_revoked=revoked,
    )
    return revoked
