"""«Изменить имя» в «Сотрудниках» (#1335): имя учётки (`users.display_name`) после приглашения.

Имя задаётся приглашением, а до сервера в РК учётки копии отеля названы должностями;
после переезда их переименуют в имена людей — люди, учётки и телефоны для подписи те же.
Новому человеку на ту же должность — новое приглашение, а не новое имя: подпись записки
принадлежит человеку (spec 0077 §5.1). Подписанные записки хранят имя и должность на день
подписи (`memo_signatures.signer_name`), поэтому переименование их не трогает.

Кто: менеджер отеля и суперадмин (права — кабинет), себе — можно, как должность. Строку
суперадмина не меняет никто (ERR-AUTH-013, spec 0044 §2). Учётка — действующая и только
этого отеля: имя у учётки одно на все её отели, и менеджер одного отеля не переименовывает
человека в другом (ERR-AUTH-008, как «не из этого отеля»).

Каждая смена — строка журнала изменений (spec 0041) «Изменено имя» с «было → стало» той же
транзакцией. Уведомления основателю нет: имя доступа не даёт, в отличие от пароля и уровня
менеджера (решение — `docs/founder-review/2026-12-07-pr1339-staff-rename.md`). Имя — PII:
в лог идут только id.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.platform.models import (
    MembershipStatus,
    StaffAction,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)


async def rename_member(
    user_id: uuid.UUID, tenant_id: uuid.UUID, display_name: str, *, actor: StaffActor
) -> bool:
    """Записать новое имя учётки сотрудника ЭТОГО отеля; то же имя — не операция (False).

    `display_name` — уже проверенная строка (кабинет: без краёв, 1…255 знаков). Нет такого,
    не действующий, не из этого отеля или состоит и в другом — ERR-AUTH-008 (404);
    суперадмин — ERR-AUTH-013 (409). FOR UPDATE на `users`: два переименования одной
    учётки пишут в журнал честную пару «было → стало»."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            user = await session.get(User, user_id, with_for_update=True)
            memberships = (
                await session.scalars(
                    select(TenantMembership).where(TenantMembership.user_id == user_id)
                )
            ).all()
            own = [row for row in memberships if row.tenant_id == tenant_id]
            if user is not None and user.is_platform_admin and own:
                raise AppError(
                    code=ERR_AUTH_SUPERADMIN_TARGET,
                    message="The superadmin account is changed only by a server command",
                    status_code=409,
                )
            if (
                user is None
                or user.status is not UserStatus.ACTIVE
                or len(own) != 1
                or own[0].status is not MembershipStatus.ACTIVE
                or len(memberships) != 1
            ):
                raise AppError(
                    code=ERR_AUTH_USER_NOT_FOUND,
                    message=f"User {user_id} is not an active member of this hotel only",
                    status_code=404,
                )
            previous = user.display_name
            if previous == display_name:
                return False
            user.display_name = display_name
            record_staff_action(
                session,
                actor,
                StaffActionRecord(
                    action=StaffAction.MEMBER_RENAMED,
                    subject_user_id=user_id,
                    subject_name=previous,
                    subject_name_to=display_name,
                ),
            )
    logger.info(
        "staff.member_renamed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        actor_user_id=str(actor.user_id),
    )
    return True
