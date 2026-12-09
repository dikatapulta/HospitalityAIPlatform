"""«Ознакомлен(а)» и «Напомнить» (spec 0077 §13.4–13.5, #1371, PR 3 серии).

Канон `memos_demands_api.py` («Получил(а)»): CSRF-щит `browser.require_json_same_origin`,
личность — `staff_auth.require_role` любого уровня, раздел выключен у отеля — 404. Отметка —
окно подтверждения в два шага (`memo_confirm.js` зовёт `…/{id}/ack/begin` и `…/complete`):
`begin_acknowledgement` / `acknowledge` модуля — только ознакомляемому выданной записки,
один раз, без образца подписи. Флаг «На ознакомление» отметку не держит — выданные записки
отмечаются и при выключенном (§13.7). «Напомнить» — только автору, не чаще раза в час
(модуль, ERR-MEMO-002 раньше срока); пуш не отметившим уходит после ответа
(`BackgroundTasks`). В логах — только id.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, ConfigDict

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos, memos_push
from hospitality.staff_portal import memos_ack_texts as ack_texts
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos import card_href
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])


class AcknowledgeIntent(BaseModel):
    """«Ознакомлен(а)» — единственное действие под именем у ознакомляемого."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["acknowledge"] = "acknowledge"


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: AcknowledgeIntent


class CompleteBody(ConfirmAnswer):
    intent: AcknowledgeIntent


async def _actor(request: Request) -> StaffContext:
    """CSRF и личность — до всего; затем раздел у отеля: выключен — 404."""
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    await memos.require_section(staff)
    return staff


@router.post("/{memo_id:uuid}/ack/begin", summary="«Ознакомлен(а)»: окно подтверждения")
async def begin(request: Request, memo_id: uuid.UUID, body: BeginBody) -> dict[str, str | None]:
    del body  # действие одно — «Ознакомлен(а)»
    staff = await _actor(request)
    started = await memos_api.begin_acknowledgement(staff, memo_id)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{memo_id:uuid}/ack/complete", summary="«Ознакомлен(а)»: ответ ключа или пароль")
async def complete(request: Request, memo_id: uuid.UUID, body: CompleteBody) -> dict[str, str]:
    staff = await _actor(request)
    marked_at = await memos_api.acknowledge(staff, memo_id, module_answer(request, body))
    return {"status": "acknowledged", "acknowledged_at": marked_at.isoformat()}


@router.post("/{memo_id:uuid}/ack/remind", summary="«Напомнить» не отметившим — автор")
async def remind(
    request: Request, memo_id: uuid.UUID, background: BackgroundTasks
) -> dict[str, int]:
    staff = await _actor(request)
    waiting = await memos_api.remind_acknowledgements(staff, memo_id)
    number = (await memos_api.memo_participants(staff, memo_id)).number
    background.add_task(
        memos_push.notify,
        staff.tenant_id,
        memo_id,
        waiting,
        ack_texts.PUSH_ACK.format(number=number),
        url=card_href(staff, memo_id),
    )
    return {"reminded": len(waiting)}
