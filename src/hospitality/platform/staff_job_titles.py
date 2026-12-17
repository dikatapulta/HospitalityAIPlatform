"""Должность сотрудника в отеле — для печатного листа служебной записки (spec 0077 §5.1).

Живёт на членстве (`TenantMembership.job_title`), как уровень и службы. Права не даёт и на
доступ не влияет, поэтому менеджер пишет её и себе; но на листе она называет подписавшего
(«Генеральный директор …»), поэтому смена — только с паролем того, кто действует (кабинет),
и строкой журнала «было → стало» (sec#44). Суперадмину — нет: в записках его нет, и строку
его учётки в кабинете не меняет никто (spec 0044 §2).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.models import MembershipStatus, StaffAction, TenantMembership, User
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)


async def set_member_job_title(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    job_title: str | None,
    *,
    actor_user_id: uuid.UUID,
    actor: StaffActor | None = None,
) -> None:
    """Записать должность сотрудника в ЭТОМ отеле; None — убрать. Идемпотентна.

    Смена — строка журнала «Изменена должность» от `actor` (было → стало, sec#44) той же
    транзакцией; None — путь без личности, строки нет. «Нет такого» и «не в моём отеле» —
    один ответ ERR-AUTH-008 (канон `staff_team._member_not_found`); суперадмин —
    ERR-AUTH-013. Должность — PII (docs/PII_REGISTRY.md): в лог идёт только «указана или
    убрана».
    """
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
            previous = membership.job_title
            if previous == job_title:
                return
            membership.job_title = job_title
            if actor is not None:
                record_staff_action(
                    session,
                    actor,
                    StaffActionRecord(
                        action=StaffAction.MEMBER_JOB_TITLE_CHANGED,
                        subject_user_id=user_id,
                        subject_name=previous,
                        subject_name_to=job_title,
                    ),
                )
    logger.info(
        "staff.member_job_title_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        filled=job_title is not None,
        actor_user_id=str(actor_user_id),
    )


async def signer_identity(
    session: AsyncSession, user_id: uuid.UUID, tenant_id: uuid.UUID
) -> tuple[str, str | None]:
    """Имя и должность сотрудника в ЭТОМ отеле — снимком в строку листа записки в момент
    подтверждения (spec 0077 §5.1, #1335). Сессия — того же действия: снимок и подпись
    ложатся одной транзакцией. Должности нет — None."""
    row = (
        await session.execute(
            select(User.display_name, TenantMembership.job_title)
            .outerjoin(
                TenantMembership,
                (TenantMembership.user_id == User.id) & (TenantMembership.tenant_id == tenant_id),
            )
            .where(User.id == user_id)
        )
    ).one()
    return row.display_name, row.job_title
