"""«Шаблоны записок», карточка «Кто утверждает записки» — менеджер (spec 0095 §5.2, #1957).

Настройка — данные отеля (`TenantConfig.memo_approver_ids`, NG-7), до `MAX_MEMO_APPROVERS` человек;
никого — повторного подтверждения нет ни у кого. Карточка есть при флаге `memo_revisions_enabled`.
Без отмеченного человека записку, изменённую после его подписи, закроют без него, поэтому
сохранение — с паролем того, кто действует (`memos_revision_api`), и строкой журнала «Изменено, кто
утверждает записки» той же транзакцией (sec#44, как у «Возврата депозита»). Уже заведённые
подтверждения настройка не меняет: их снял день правки (`approvals.request_approvals`).
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.memo_config import MAX_MEMO_APPROVERS
from hospitality.platform.models import StaffAction
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos_people import directory, picker_row

logger = get_logger(module=__name__)


class ApproversInput(BaseModel):
    """Карточка целиком: кто отмечен и пароль того, кто сохраняет."""

    model_config = ConfigDict(extra="forbid")

    user_ids: list[uuid.UUID] = Field(max_length=MAX_MEMO_APPROVERS)
    password: str | None = Field(default=None, max_length=256)


async def save(staff: StaffContext, body: ApproversInput) -> None:
    """«Сохранить»: список целиком под блокировкой строки тенанта. Не действующий сотрудник отеля
    или суперадмин — ERR-PLATFORM-002 `people`."""
    people = await directory(staff)
    chosen = tuple(dict.fromkeys(body.user_ids))
    if any(user_id not in people or not people[user_id].active for user_id in chosen):
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Request validation failed",
            status_code=422,
            details=[{"field": "memo_approver_ids", "reason": "people"}],
        )
    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            await mutate_tenant_config(
                session,
                staff.tenant_id,
                lambda config: config.model_copy(update={"memo_approver_ids": chosen}),
            )
            record_staff_action(
                session, staff.actor(), StaffActionRecord(action=StaffAction.MEMO_APPROVERS_SAVED)
            )
    logger.info("staff.memo_approvers_saved", count=len(chosen), user_id=str(staff.user_id))


async def settings_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any] | None:
    """Карточка на «Шаблонах записок»; флаг у отеля снят — None. Ушедшего из отеля в списке нет:
    сохранение снимет его с настройки."""
    if not config.memo_revisions_enabled:
        return None
    people = await directory(staff)
    active = sorted(
        ((user_id, person) for user_id, person in people.items() if person.active),
        key=lambda item: item[1].name.casefold(),
    )
    return {
        "api": f"/staff/{staff.tenant_slug}/api/memos/templates/approvers",
        "max": MAX_MEMO_APPROVERS,
        "people": [
            {**picker_row(people, user_id, person), "checked": user_id in config.memo_approver_ids}
            for user_id, person in active
        ],
        "empty": not config.memo_approver_ids,
        "texts": {
            "title": rtexts.APPROVERS_TITLE,
            "intro": rtexts.APPROVERS_INTRO.format(count=MAX_MEMO_APPROVERS),
            "people": rtexts.APPROVERS_PEOPLE,
            "none": rtexts.APPROVERS_NONE,
            "note": rtexts.APPROVERS_NOTE,
            "password": dtexts.SETTINGS_CONFIRM_LABEL,
            "save": rtexts.APPROVERS_SAVE,
        },
        "messages": {
            **rtexts.APPROVERS_MESSAGES,
            "many": rtexts.APPROVERS_MESSAGES["many"].format(count=MAX_MEMO_APPROVERS),
        },
        "picker": {**texts.RECIPIENT_TEXTS, **dtexts.PICKER},
    }
