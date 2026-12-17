"""«Возврат депозита за банкет» (spec 0095 §3, §8; PR 4а серии #1397): настройка шаблона
менеджером и расчёт для черновика.

Канон `memos_templates_api.py`: CSRF-щит `require_json_same_origin`, личность —
`staff_auth.require_role`, раздел выключен у отеля — 404.
- `POST …/api/memos/templates/deposit` — менеджер, с паролем того, кто сохраняет (sec#44:
  люди на шагах решают возврат денег; ERR-AUTH-017, бюджет — ERR-AUTH-006); флаг шаблона
  снят — 404; карточка заполнена неверно — 422 ERR-PLATFORM-002 с причиной `fill`,
  `people` или `tiers`.
- `POST …/api/memos/deposit/calc` — любой уровень: строка расчёта по нынешним правилам отеля
  (`memos_api.calculate_deposit` — одна функция для черновика, карточки, печати и архива);
  шаблона нет в черновике — 404. Записку не трогает: отправка считает заново.
"""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, HTTPException, Request

from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.staff_portal import memos, memos_deposit, memos_deposit_settings
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.team_api import require_grant_password

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)


@router.post(
    "/templates/deposit", summary="«Шаблоны записок»: настройка «Возврата депозита» (spec 0095)"
)
async def save_deposit_template(
    request: Request, body: memos_deposit_settings.DepositSettingsInput
) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    config = await memos.require_section(staff)
    if not config.memo_deposit_refund_enabled:
        raise HTTPException(status_code=404)
    await require_grant_password(request, staff, body.password)
    await memos_deposit_settings.save_settings(staff, body)
    return {"ok": True}


@router.post("/deposit/calc", summary="Расчёт удержания для черновика (spec 0095 §3)")
async def deposit_calc(request: Request, body: memos_api.DepositFields) -> dict[str, str]:
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    config = await memos.require_section(staff)
    template = memos_api.deposit_template(config)
    if template is None:
        raise HTTPException(status_code=404)
    calc = memos_api.calculate_deposit(body, template.tiers)
    return {"line": memos_deposit.calc_line(calc)}
