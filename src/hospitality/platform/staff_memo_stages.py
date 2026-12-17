"""Этап подписи служебных записок у сотрудника (spec 0077 §3, #1278).

Живёт на членстве (`TenantMembership.memo_stage`, `memo_stage_required`), как должность
(`staff_job_titles`). Уровня в кабинете он не даёт, но «обязательный» — право получить,
прочесть и решить каждую новую записку авторов с этапом ниже (`memos.route`, sec#44):
поэтому смена — только с паролем того, кто действует (кабинет), и строкой журнала
«было → стало». Себе менеджер его пишет тоже. Суперадмину — нет: в записках его нет.
Маршрут уже отправленной записки правка не меняет: этап каждого получателя записан в её
лист отправкой.

Здесь же отметка «Руководство» (spec 0077 §6, #1394): её правило — этап подписи, поэтому
менеджер пишет их одной формой. Действует она только у `senior` (`memos.access`); уже выданные
требования правка не трогает.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.platform.models import (
    MAX_MEMO_STAGE,
    MembershipStatus,
    StaffAction,
    TenantMembership,
    User,
)
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)


def stage_label(stage: int | None, required: bool, leadership: bool) -> str:
    """Этап словами для строки журнала: «без этапа», «этап 3, обязательный, руководство»."""
    parts = [f"этап {stage}" if stage is not None else "без этапа"]
    if required:
        parts.append("обязательный")
    if leadership:
        parts.append("руководство")
    return ", ".join(parts)


async def set_member_memo_stage(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    stage: int | None,
    *,
    required: bool,
    actor_user_id: uuid.UUID,
    leadership: bool | None = None,
    actor: StaffActor | None = None,
) -> None:
    """Записать этап сотрудника в ЭТОМ отеле; None — снять (и отметку «обязательный» с ним).
    `leadership` — отметка «Руководство», от этапа не зависит; None — оставить как есть.
    Идемпотентна. Номер вне 1…9 отсекает схема кабинета; здесь — ещё раз, как инвариант.

    Смена — строка журнала «Изменён этап подписи» от `actor` (было → стало, sec#44) той же
    транзакцией; None — путь без личности, строки нет. Сессия — в контексте отеля: журнал
    под RLS, членство вне её пишется в той же сессии.

    «Нет такого» и «не в моём отеле» — один ответ ERR-AUTH-008 (канон
    `staff_team._member_not_found`); суперадмин — ERR-AUTH-013."""
    if stage is not None and not 1 <= stage <= MAX_MEMO_STAGE:
        raise ValueError(f"memo stage must be 1..{MAX_MEMO_STAGE}")
    required = required and stage is not None
    with tenant_context(tenant_id):
        async with session_scope() as session:
            row = (
                await session.execute(
                    select(TenantMembership, User.is_platform_admin)
                    .join(User, TenantMembership.user_id == User.id)
                    .where(
                        TenantMembership.user_id == user_id,
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.status == MembershipStatus.ACTIVE,
                    )
                    .with_for_update(of=TenantMembership)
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
            if leadership is None:
                leadership = membership.memo_leadership
            before = (
                membership.memo_stage,
                membership.memo_stage_required,
                membership.memo_leadership,
            )
            if before == (stage, required, leadership):
                return
            membership.memo_stage = stage
            membership.memo_stage_required = required
            membership.memo_leadership = leadership
            if actor is not None:
                record_staff_action(
                    session,
                    actor,
                    StaffActionRecord(
                        action=StaffAction.MEMBER_MEMO_STAGE_CHANGED,
                        subject_user_id=user_id,
                        subject_name=stage_label(*before),
                        subject_name_to=stage_label(stage, required, leadership),
                    ),
                )
    logger.info(
        "staff.member_memo_stage_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        stage=stage,
        required=required,
        leadership=leadership,
        actor_user_id=str(actor_user_id),
    )
