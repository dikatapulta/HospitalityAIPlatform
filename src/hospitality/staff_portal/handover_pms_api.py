"""JSON-действие «Подтянуть из Opera» экрана «Касса» (spec 0103 §7, #1566); зовёт `handover.js`.

Право и щит — как у остальных действий кассы (`handover_cash_api.py`): служба ресепшена любого
уровня и менеджер за `require_json_same_origin`; раздел, состояние и старшинство проверяет модуль
`shift_handover`. Отчёта оплат ещё не было или у отеля нет соответствия кодов — 409
ERR-HANDOVER-006; черновика нет — 409 ERR-HANDOVER-002. Ответ — `{status}`, страница
перезагружается: колонка «Опера» и пометки приходят с ней. Сумм в логах нет.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.staff_portal import browser

router = APIRouter(prefix="/{tenant_slug}/api/handover", tags=["staff-portal"])

_reception: Final = staff_auth.require_role(StaffRole.MANAGER, or_reception=True)


@router.post("/{handover_id}/pull-pms", summary="Касса: «Подтянуть из Opera» (spec 0103 §7)")
async def pull_handover_pms(request: Request, handover_id: uuid.UUID) -> dict[str, str]:
    browser.require_json_same_origin(request)
    staff = await _reception(request)
    handover = await handover_api.pull_from_pms(staff, handover_id)
    return {"status": handover.status.value}
