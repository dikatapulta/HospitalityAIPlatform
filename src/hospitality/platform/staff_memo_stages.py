"""Этап подписи служебных записок у сотрудника (spec 0077 §3, #1278).

Живёт на членстве (`TenantMembership.memo_stage`, `memo_stage_required`), как должность
(`staff_job_titles`): права в кабинете не даёт, а только ставит сотрудника в очередь подписи —
поэтому менеджер пишет его и себе. Суперадмину — нет: в записках его нет. Маршрут уже
отправленной записки правка не меняет: этап каждого получателя записан в её лист отправкой.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select

from hospitality.platform.models import MembershipStatus, TenantMembership, User
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

MAX_MEMO_STAGE: Final = 9


async def set_member_memo_stage(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    stage: int | None,
    *,
    required: bool,
    actor_user_id: uuid.UUID,
) -> None:
    """Записать этап сотрудника в ЭТОМ отеле; None — снять (и отметку «обязательный» с ним).
    Идемпотентна. Номер вне 1…9 отсекает схема кабинета; здесь — ещё раз, как инвариант.

    «Нет такого» и «не в моём отеле» — один ответ ERR-AUTH-008 (канон
    `staff_team._member_not_found`); суперадмин — ERR-AUTH-013."""
    if stage is not None and not 1 <= stage <= MAX_MEMO_STAGE:
        raise ValueError(f"memo stage must be 1..{MAX_MEMO_STAGE}")
    required = required and stage is not None
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(TenantMembership, User.is_platform_admin)
                .join(User, TenantMembership.user_id == User.id)
                .where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
        ).one_or_none()
        if row is None:
            raise AppError(
                code=ERR_AUTH_USER_NOT_FOUND,
                message=f"User {user_id} is not an active member of this hotel",
                status_code=404,
            )
        membership, is_platform_admin = row
        if is_platform_admin:
            raise AppError(
                code=ERR_AUTH_SUPERADMIN_TARGET,
                message="The superadmin account is changed only by a server command",
                status_code=409,
            )
        if (membership.memo_stage, membership.memo_stage_required) == (stage, required):
            return
        membership.memo_stage = stage
        membership.memo_stage_required = required
    logger.info(
        "staff.member_memo_stage_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        stage=stage,
        required=required,
        actor_user_id=str(actor_user_id),
    )
