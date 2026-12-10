"""Хранитель архива служебных записок — отметка на членстве (spec 0088 §3).

Хранитель раз в месяц скачивает архив записок отеля (`modules/memos/archive.py`) —
единственный, кому чужие записки доступны не как участнику. Поэтому отметку ставит и
снимает только суперадмин, по приказу отеля: менеджер назначил бы сам себя. Себе
суперадмин её не ставит (ERR-AUTH-011), другому суперадмину тоже (ERR-AUTH-013).

Хранителей в отеле не больше двух, а с флагом `memo_archive_selection_enabled`
(допсоглашение № 1, #1396) — пяти (ERR-AUTH-021): счёт — под блокировкой строки
отеля, иначе два назначения разом дали бы лишнего. `FOR NO KEY UPDATE`, а не
`FOR UPDATE`: вставки строк этого отеля (FK) назначение не ждут.

Назначение гасит живые ссылки нового пароля сотрудника: выданную раньше менеджером он
мог бы открыть сам и войти хранителем; новую хранителю выдаёт только суперадмин
(`staff_superadmin.issue_password_reset`).

Каждая смена — строка журнала изменений (spec 0041) и `SuperadminActed` основателю в
той же транзакции. Право проверяется по базе на каждом шаге архива
(`memo_archive_access`): отключённый и стёртый сотрудник теряет его сразу, хотя
отметка на отозванном членстве остаётся. В логах — id, без имён и логинов.

Суперадмин отеля — хранитель по умолчанию, без отметки (слово основателя 08.12, #1358):
архив ему открыт, пока живы его учётка и членство в отеле. В предел он не входит —
это предел сотрудников отеля, — а его скачивание отель видит: строка журнала выгрузок,
пуш менеджерам и `SuperadminActed` основателю (`modules/memos/archive.py`).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Collection
from typing import Final

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.config import TENANT_NOT_CONFIGURED_ERROR_CODE, load_tenant_config
from hospitality.platform.events import SuperadminActed, SuperadminActionKind
from hospitality.platform.models import (
    MembershipStatus,
    StaffAction,
    Tenant,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_superadmin import (
    expire_member_resets,
    load_member_target,
    require_active_superadmin,
)
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_ARCHIVE_KEEPERS_LIMIT: Final = "ERR-AUTH-021"

# Предел до допсоглашения № 1 и после него (spec 0088 §3, #1396).
MAX_MEMO_ARCHIVE_KEEPERS: Final = 2
MAX_MEMO_ARCHIVE_KEEPERS_EXTENDED: Final = 5


async def keepers_limit(tenant_id: uuid.UUID) -> int:
    """Сколько назначенных хранителей можно отелю: флаг допсоглашения поднимает предел.
    Конфига нет — онбординг не завершён, допсоглашения тоже: предел прежний."""
    async with platform_session_scope() as session:
        try:
            config = await load_tenant_config(session, tenant_id)
        except AppError as exc:
            if exc.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
                raise
            return MAX_MEMO_ARCHIVE_KEEPERS
    if config.memo_archive_selection_enabled:
        return MAX_MEMO_ARCHIVE_KEEPERS_EXTENDED
    return MAX_MEMO_ARCHIVE_KEEPERS


def _active_keepers(tenant_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    return (
        TenantMembership.tenant_id == tenant_id,
        TenantMembership.memo_archive_keeper.is_(True),
        TenantMembership.status == MembershipStatus.ACTIVE,
        User.status == UserStatus.ACTIVE,
        User.is_platform_admin.is_(False),
    )


class MemoArchiveAccess(enum.StrEnum):
    """Чьё право на архив записок отеля: назначенного хранителя или суперадмина (#1358)."""

    KEEPER = "keeper"
    SUPERADMIN = "superadmin"


async def memo_archive_access(user_id: uuid.UUID, tenant_id: uuid.UUID) -> MemoArchiveAccess | None:
    """Право на архив записок этого отеля по базе: действующий хранитель с отметкой или
    действующий суперадмин с действующим членством; иначе None."""
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(User.is_platform_admin, TenantMembership.memo_archive_keeper)
                .join(User, TenantMembership.user_id == User.id)
                .where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                    User.status == UserStatus.ACTIVE,
                )
            )
        ).first()
    if row is None:
        return None
    is_platform_admin, keeper = row
    if is_platform_admin:
        return MemoArchiveAccess.SUPERADMIN
    return MemoArchiveAccess.KEEPER if keeper else None


async def superadmin_ids(user_ids: Collection[uuid.UUID]) -> frozenset[uuid.UUID]:
    """Кто из этих учёток — суперадмин: строку его выгрузки кабинет подписывает
    «Суперадмин», а не именем сотрудника (spec 0088 §5)."""
    if not user_ids:
        return frozenset()
    async with platform_session_scope() as session:
        found = await session.scalars(
            select(User.id).where(User.id.in_(set(user_ids)), User.is_platform_admin.is_(True))
        )
        return frozenset(found)


async def set_memo_archive_keeper(
    user_id: uuid.UUID, tenant_id: uuid.UUID, *, keeper: bool, actor: StaffActor
) -> bool:
    """Назначить или снять хранителя архива записок отеля (spec 0088 §3).

    `actor` — суперадмин (иначе ERR-AUTH-003). Назначают действующего сотрудника любого
    уровня; снять можно и с отключённого. Идемпотентна: то же самое — не операция (False)."""
    limit = await keepers_limit(tenant_id)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            await require_active_superadmin(session, actor.user_id)
            await session.execute(
                select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True)
            )
            user, membership = await load_member_target(session, user_id, tenant_id, actor.user_id)
            if membership.memo_archive_keeper == keeper:
                return False
            if keeper:
                await _require_room(session, user, membership, limit)
                await expire_member_resets(session, user_id)
            membership.memo_archive_keeper = keeper
            record_staff_action(
                session,
                actor,
                StaffActionRecord(
                    action=StaffAction.MEMO_ARCHIVE_KEEPER_SET
                    if keeper
                    else StaffAction.MEMO_ARCHIVE_KEEPER_REMOVED
                ),
            )
            await publish(
                session,
                SuperadminActed(
                    kind=SuperadminActionKind.MEMO_ARCHIVE_KEEPER_SET
                    if keeper
                    else SuperadminActionKind.MEMO_ARCHIVE_KEEPER_REMOVED,
                    occurred_at=utc_now(),
                    actor_user_id=actor.user_id,
                    target_user_id=user_id,
                    target_role=membership.role_key,
                ),
            )
    logger.info(
        "staff.memo_archive_keeper_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        keeper=keeper,
        actor_user_id=str(actor.user_id),
    )
    return True


async def _require_room(
    session: AsyncSession, user: User, membership: TenantMembership, limit: int
) -> None:
    """Новый хранитель — действующий сотрудник, и место для него есть."""
    if user.status is not UserStatus.ACTIVE or membership.status is not MembershipStatus.ACTIVE:
        raise AppError(
            code=ERR_AUTH_USER_NOT_FOUND,
            message=f"User {user.id} is not an active member of this hotel",
            status_code=404,
        )
    keepers = await session.scalar(
        select(func.count())
        .select_from(TenantMembership)
        .join(User, TenantMembership.user_id == User.id)
        .where(*_active_keepers(membership.tenant_id))
    )
    if (keepers or 0) >= limit:
        raise AppError(
            code=ERR_AUTH_ARCHIVE_KEEPERS_LIMIT,
            message=f"The hotel already has {limit} memo archive keepers",
            status_code=409,
        )
