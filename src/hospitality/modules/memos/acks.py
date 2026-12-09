"""Список «На ознакомление» (spec 0077 §13.1–13.2, #1371): выбор черновика → люди.

Черновик хранит выбор как есть — службы и людей (`memos.ack_service_keys`,
`ack_user_ids`); отправка раскрывает службы по нынешним «Сотрудникам» и пишет список
строками `memo_acknowledgements` — дальше он не меняется и входит в хэш содержимого.
Автор и получатели «На подпись» выпадают сами: подписавший записку её прочёл.
Сохранение черновика проверяет то же, чтобы автор узнал об ошибке до отправки.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING

from hospitality.modules.memos.access import active_members, invalid_input
from hospitality.modules.memos.models import MemoAcknowledgement
from hospitality.modules.memos.schemas import MAX_ACKNOWLEDGERS

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext


async def plan_acks(
    staff: StaffContext,
    service_keys: Collection[str],
    user_ids: Collection[uuid.UUID],
    signers: Collection[uuid.UUID],
    *,
    enabled: bool,
) -> list[uuid.UUID]:
    """Ознакомляемые по нынешним «Сотрудникам», по id. Выбор при выключенном флаге отеля —
    `disabled`; выбранный ушёл из отеля (или это суперадмин) — `not_a_member`; больше
    `MAX_ACKNOWLEDGERS` — `too_many` (ERR-PLATFORM-002)."""
    if not service_keys and not user_ids:
        return []
    if not enabled:
        raise invalid_input("ack_user_ids", "disabled")
    active = await active_members(staff.tenant_id)
    chosen: set[uuid.UUID] = set()
    for user_id in user_ids:
        if user_id not in active:
            raise invalid_input("ack_user_ids", "not_a_member")
        chosen.add(user_id)
    keys = set(service_keys)
    chosen.update(
        user_id for user_id, member in active.items() if keys.intersection(member.service_keys)
    )
    chosen.discard(staff.user_id)
    chosen.difference_update(signers)
    if len(chosen) > MAX_ACKNOWLEDGERS:
        raise invalid_input("ack_user_ids", "too_many")
    return sorted(chosen)


def ack_sheet(
    tenant_id: uuid.UUID, memo_id: uuid.UUID, user_ids: Collection[uuid.UUID]
) -> list[MemoAcknowledgement]:
    """Строки листа ознакомления без отметки — их пишет отправка."""
    return [
        MemoAcknowledgement(id=uuid.uuid4(), tenant_id=tenant_id, memo_id=memo_id, user_id=user_id)
        for user_id in user_ids
    ]
