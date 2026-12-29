"""Панель оператора: первый менеджер отеля — шаг 5 мастера (spec 0097 §4 п. 5).

Единственная дорога оператора к людям отеля: приглашение уровня «Менеджер», пока у отеля
нет активного менеджера. Выпуск и «Новая ссылка» — те же `staff_invites.create_invite` и
`staff_invite_reissue.reissue_invite`, что у «Сотрудников» (P-12): лимит выпуска
(ERR-AUTH-019), потолок ожидающих менеджеров (ERR-AUTH-020) и уведомление основателю
`manager_invite_issued` в той же транзакции — их. Строки журнала изменений отеля нет:
у оператора нет личности в отеле (`actor` None, spec 0097 §12).

Активный менеджер — членство `manager` в статусе `active` у активной учётки; суперадмин
отеля — тоже менеджер (spec 0044 §2). Есть — отказ ERR-AUTH-024 (409): сотрудников
приглашает менеджер. Проверка и выпуск не атомарны: менеджер, принявший ссылку между
ними, оставит рядом второе приглашение — его видно в «Сотрудниках», о его выпуске
пришло уведомление.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from pydantic import BaseModel
from sqlalchemy import func, select

from hospitality.platform import staff_invite_reissue, staff_invites
from hospitality.platform.models import (
    MembershipStatus,
    StaffInvite,
    StaffRole,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.staff_invites import StaffInviteGrant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Код каталога (docs/runbooks/errors.md, R-8).
ERR_AUTH_HOTEL_HAS_MANAGER: Final = "ERR-AUTH-024"


class ManagerInvite(BaseModel):
    """Приглашение менеджера в шаге 5: ждёт принятия или недавно истекло («Новая ссылка»)."""

    invite_id: uuid.UUID
    invited_name: str
    login: str
    expires_at: datetime
    expired: bool


async def has_active_manager(tenant_id: uuid.UUID) -> bool:
    """Есть ли у отеля активный менеджер: членство `manager` `active` у активной учётки."""
    async with platform_session_scope() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(TenantMembership)
            .join(User, User.id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.role_key == StaffRole.MANAGER,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
    return bool(count)


async def manager_invites(tenant_id: uuid.UUID) -> list[ManagerInvite]:
    """Ожидающие и недавно истёкшие приглашения уровня «Менеджер», ожидающие — первыми."""
    pending = await staff_invites.list_pending_invites(tenant_id)
    expired = await staff_invite_reissue.list_expired_invites(tenant_id)
    return [
        ManagerInvite(
            invite_id=view.invite_id,
            invited_name=view.invited_name,
            login=view.login,
            expires_at=view.expires_at,
            expired=is_expired,
        )
        for views, is_expired in ((pending, False), (expired, True))
        for view in views
        if view.role_key is StaffRole.MANAGER
    ]


async def invite_first_manager(
    tenant_id: uuid.UUID, invited_name: str, staff_login: str, *, operator_user_id: uuid.UUID
) -> StaffInviteGrant:
    """Ссылка-приглашение уровня «Менеджер» от оператора; менеджер уже есть — ERR-AUTH-024.
    Формат и занятость логина — ERR-AUTH-012 (422 / 409) из `create_invite`."""
    await _require_no_manager(tenant_id, operator_user_id)
    return await staff_invites.create_invite(
        tenant_id,
        StaffRole.MANAGER,
        invited_name,
        staff_login,
        invited_by=operator_user_id,
    )


async def reissue_manager_invite(
    tenant_id: uuid.UUID, invite_id: uuid.UUID, *, operator_user_id: uuid.UUID
) -> StaffInviteGrant:
    """«Новая ссылка» у приглашения менеджера этого отеля. Приглашение другого уровня —
    ERR-AUTH-004, как чужое: оператор выпускает только менеджера. Уровень после выпуска
    не меняется, поэтому чтение до `reissue_invite` с ним не гоняется."""
    await _require_no_manager(tenant_id, operator_user_id)
    async with platform_session_scope() as session:
        role = await session.scalar(
            select(StaffInvite.role_key).where(
                StaffInvite.id == invite_id, StaffInvite.tenant_id == tenant_id
            )
        )
    if role is not StaffRole.MANAGER:
        raise staff_invites.invalid_invite()
    return await staff_invite_reissue.reissue_invite(
        invite_id, tenant_id=tenant_id, actor_user_id=operator_user_id
    )


async def _require_no_manager(tenant_id: uuid.UUID, operator_user_id: uuid.UUID) -> None:
    if not await has_active_manager(tenant_id):
        return
    logger.info(
        "operator.manager_invite_refused",
        error_code=ERR_AUTH_HOTEL_HAS_MANAGER,
        tenant_id=str(tenant_id),
        operator_user_id=str(operator_user_id),
    )
    raise AppError(
        code=ERR_AUTH_HOTEL_HAS_MANAGER,
        message="This hotel already has a manager — staff are invited by the manager",
        status_code=409,
    )
