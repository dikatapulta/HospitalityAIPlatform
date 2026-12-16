"""Доступ к табелю — отметка на членстве (spec 0096 §8): `keeper` ведёт, `viewer` смотрит.

В табеле — когда и где проходил работник, опоздания и коды отсутствия, в том числе больничный.
Поэтому уровень (`StaffRole`) прав на него не даёт: раздел видят только те, кому суперадмин
поставил отметку по приказу отеля. Себе суперадмин её не ставит (ERR-AUTH-011), другому
суперадмину тоже (ERR-AUTH-013) — канон `staff_memo_archive.py`. Суперадмину раздела нет:
он настраивает терминалы и источник, а не читает табель.

Ведущих табель (`keeper`) в отеле не больше `TenantConfig.timesheet.max_keepers` (умолчание 5,
ERR-AUTH-022): счёт — под блокировкой строки отеля, иначе два назначения разом дали бы лишнего.
Смотрящих предел не ограничивает.

Отметка гасит живые ссылки нового пароля сотрудника, а новую ему выдаёт только суперадмин
(`staff_superadmin._holds_guarded_access`): иначе менеджер, выдавший ссылку, вошёл бы
в табель под чужой учёткой. Каждая смена — строка журнала изменений (spec 0041) и
`SuperadminActed` основателю в той же транзакции. Право проверяется по базе на каждом шаге:
отключённый и стёртый сотрудник теряет его сразу. В логах — id, без имён и логинов.
"""

from __future__ import annotations

import enum
import uuid
from typing import Final

from sqlalchemy import func, select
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
from hospitality.platform.timesheet_config import DEFAULT_TIMESHEET_MAX_KEEPERS
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_TIMESHEET_KEEPERS_LIMIT: Final = "ERR-AUTH-022"


class TimesheetAccess(enum.StrEnum):
    """Отметка доступа к табелю на членстве (spec 0096 §8)."""

    KEEPER = "keeper"  # «ведёт табель»: правит, закрывает месяц, грузит файлы
    VIEWER = "viewer"  # «смотрит и скачивает»

    @classmethod
    def parse(cls, value: str | None) -> TimesheetAccess | None:
        """Значение колонки; незнакомое (запись нового образа после отката) — нет доступа."""
        known = {member.value: member for member in cls}
        return known.get(value) if value is not None else None


async def timesheet_access(user_id: uuid.UUID, tenant_id: uuid.UUID) -> TimesheetAccess | None:
    """Доступ к табелю этого отеля по базе: действующие учётка и членство с отметкой; иначе None."""
    async with platform_session_scope() as session:
        value = await session.scalar(
            select(TenantMembership.timesheet_access)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.user_id == user_id,
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
                User.is_platform_admin.is_(False),
            )
        )
    return TimesheetAccess.parse(value)


async def keepers_limit(tenant_id: uuid.UUID) -> int:
    """Сколько ведущих табель можно отелю; конфига нет — умолчание spec 0096 §9."""
    async with platform_session_scope() as session:
        try:
            config = await load_tenant_config(session, tenant_id)
        except AppError as exc:
            if exc.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
                raise
            return DEFAULT_TIMESHEET_MAX_KEEPERS
    return config.timesheet.max_keepers


async def set_timesheet_access(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    *,
    access: TimesheetAccess | None,
    actor: StaffActor,
) -> bool:
    """Поставить, сменить или снять (`None`) отметку доступа к табелю (spec 0096 §8).

    `actor` — суперадмин (иначе ERR-AUTH-003). Ставят действующему сотруднику любого уровня;
    снять можно и с отключённого. Идемпотентна: то же самое — не операция (False)."""
    limit = await keepers_limit(tenant_id)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            await require_active_superadmin(session, actor.user_id)
            await session.execute(
                select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True)
            )
            user, membership = await load_member_target(session, user_id, tenant_id, actor.user_id)
            before = TimesheetAccess.parse(membership.timesheet_access)
            if before is access:
                return False
            if access is not None:
                _require_active(user, membership)
                if access is TimesheetAccess.KEEPER:
                    await _require_keeper_place(session, tenant_id, limit)
                if before is None:
                    await expire_member_resets(session, user_id)
            membership.timesheet_access = access.value if access is not None else None
            granted = access is not None
            record_staff_action(
                session,
                actor,
                StaffActionRecord(
                    action=StaffAction.TIMESHEET_ACCESS_SET
                    if granted
                    else StaffAction.TIMESHEET_ACCESS_REMOVED
                ),
            )
            await publish(
                session,
                SuperadminActed(
                    kind=SuperadminActionKind.TIMESHEET_ACCESS_SET
                    if granted
                    else SuperadminActionKind.TIMESHEET_ACCESS_REMOVED,
                    occurred_at=utc_now(),
                    actor_user_id=actor.user_id,
                    target_user_id=user_id,
                    target_role=membership.role_key,
                ),
            )
    logger.info(
        "staff.timesheet_access_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        access=access.value if access is not None else None,
        actor_user_id=str(actor.user_id),
    )
    return True


def _require_active(user: User, membership: TenantMembership) -> None:
    if user.status is not UserStatus.ACTIVE or membership.status is not MembershipStatus.ACTIVE:
        raise AppError(
            code=ERR_AUTH_USER_NOT_FOUND,
            message=f"User {user.id} is not an active member of this hotel",
            status_code=404,
        )


async def _require_keeper_place(session: AsyncSession, tenant_id: uuid.UUID, limit: int) -> None:
    keepers = await session.scalar(
        select(func.count())
        .select_from(TenantMembership)
        .join(User, TenantMembership.user_id == User.id)
        .where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.timesheet_access == TimesheetAccess.KEEPER.value,
            TenantMembership.status == MembershipStatus.ACTIVE,
            User.status == UserStatus.ACTIVE,
        )
    )
    if (keepers or 0) >= limit:
        raise AppError(
            code=ERR_AUTH_TIMESHEET_KEEPERS_LIMIT,
            message=f"The hotel already has {limit} timesheet keepers",
            status_code=409,
        )
