"""Отметка доступа к разделу «Ответы на отзывы» на членстве (spec 0111 §3–§4, #1658).

Ответ на отзыв — публичный текст от имени отеля, и публикует его гость-релейшн, а не каждый
сотрудник: ни уровень «Сотрудник» или «Старший», ни служба раздела не открывают. Отметку ставит
менеджер отеля в «Сотрудниках», как доступ к «Продажам» (канон `staff_sales_access.py`): раздел
ничего чужого не показывает и не хранит, поэтому суперадмин для неё не нужен. Самому менеджеру
раздел открыт уровнем — он же его и настраивает.

Каждая смена — строка журнала изменений той же транзакцией (spec 0041). В логах — id, без имён.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.platform.models import MembershipStatus, StaffAction, TenantMembership, User
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)


async def set_member_reviews_access(
    user_id: uuid.UUID, tenant_id: uuid.UUID, *, access: bool, actor: StaffActor
) -> None:
    """Дать или снять доступ сотруднику ЭТОГО отеля. Идемпотентна; действует со следующего
    запроса сотрудника, как смена уровня.

    «Нет такого» и «не в моём отеле» — один ответ ERR-AUTH-008 (канон
    `staff_team._member_not_found`); суперадмин — ERR-AUTH-013."""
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
            if membership.reviews_access is access:
                return
            membership.reviews_access = access
            record_staff_action(
                session,
                actor,
                StaffActionRecord(
                    action=StaffAction.REVIEWS_ACCESS_SET
                    if access
                    else StaffAction.REVIEWS_ACCESS_REMOVED,
                    subject_user_id=user_id,
                ),
            )
    logger.info(
        "staff.member_reviews_access_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        reviews_access=access,
        actor_user_id=str(actor.user_id),
    )
