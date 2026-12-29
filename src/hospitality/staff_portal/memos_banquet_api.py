"""Действия банкета (spec 0117 §3, §6; #1897, #1902): расчёт для формы, «Создать три записки»,
«Изменить» и «Отменить мероприятие», стандарты и порядки трёх записок.

Канон `memos_execution_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role`, раздел выключен у отеля — 404. Кто вправе — модуль: вести банкеты,
предлагать и утверждать стандарт — названные в настройке, прочим ERR-MEMO-001.
- `POST …/banquets/calc` — расчёт, пока заполняют форму: строки, как на листе; ничего не пишет;
- `POST …/banquets` — мероприятие и три черновика; ответ — правка первого из них;
- `POST …/{id}/banquet/begin`, `…/complete` — изменить или отменить мероприятие записки окном
  подтверждения (`memo_confirm.js` с `{id}/banquet`), без образца подписи; ответ — куда идти: правка
  первого нового черновика или та же записка. Пуш — каждому, до кого дошла закрытая записка;
- `POST …/banquets/standards` — новая версия; пуш тому, кто утверждает;
- `POST …/banquets/standards/{id}/begin`, `…/complete` — «Утвердить» окном подтверждения
  (`memo_confirm.js` с `banquets/standards/{id}`), без образца подписи;
- `POST …/templates/banquets` — менеджер, с паролем того, кто сохраняет (sec#44); флаг выплат снят —
  404; что можно сохранить — модуль (`banquet_settings.py`), причины — ERR-PLATFORM-002.
В логах — id; без названий, чисел и сумм.
"""

from __future__ import annotations

import uuid
from typing import Final, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos, memos_banquet_event, memos_banquets, memos_push
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos import base_path, card_href
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer
from hospitality.staff_portal.team_api import require_grant_password

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)


class ApproveIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["approve"]


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: ApproveIntent


class CompleteBody(ConfirmAnswer):
    intent: ApproveIntent


class EventBeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: memos_api.BanquetIntent


class EventCompleteBody(ConfirmAnswer):
    intent: memos_api.BanquetIntent


class StandardBody(BaseModel):
    """Числа новой версии; вид записки — `rules.kind`."""

    model_config = ConfigDict(extra="forbid")

    rules: memos_api.BanquetRules


class BanquetSettingsInput(memos_api.BanquetRoutesInput):
    """Карточка банкетов целиком и пароль того, кто сохраняет."""

    password: str | None = Field(default=None, max_length=256)


async def _actor(request: Request) -> tuple[StaffContext, TenantConfig]:
    """CSRF и личность — до всего; затем раздел у отеля: выключен — 404."""
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    return staff, await memos.require_section(staff)


@router.post("/banquets/calc", summary="Расчёт банкета по стандартам отеля (spec 0117 §6)")
async def calc(request: Request, body: memos_api.BanquetSums) -> dict[str, list[dict[str, object]]]:
    staff, _ = await _actor(request)
    found = await memos_api.preview_banquet(staff, body)
    return {
        "kinds": [
            {"name": btexts.KIND_NAMES[kind], "rows": memos_banquets.calc_rows(found[kind])}
            for kind in btexts.KIND_NAMES
            if kind in found
        ]
    }


@router.post("/banquets", summary="«Создать три записки» банкета (spec 0117 §6)")
async def create(request: Request, body: memos_api.BanquetInput) -> dict[str, str]:
    staff, _ = await _actor(request)
    first, *_ = await memos_api.create_banquet(staff, body)
    return {"href": f"{card_href(staff, first)}/edit"}


@router.post(
    "/{memo_id:uuid}/banquet/begin",
    summary="Изменить или отменить мероприятие: окно (spec 0117 §6)",
)
async def begin_event(
    request: Request, memo_id: uuid.UUID, body: EventBeginBody
) -> dict[str, str | None]:
    staff, _ = await _actor(request)
    started = await memos_api.begin_banquet_change(staff, memo_id, body.intent)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post(
    "/{memo_id:uuid}/banquet/complete",
    summary="Изменить или отменить мероприятие: ключ или пароль",
)
async def complete_event(
    request: Request, memo_id: uuid.UUID, body: EventCompleteBody, background: BackgroundTasks
) -> dict[str, str]:
    staff, _ = await _actor(request)
    done = await memos_api.complete_banquet_change(
        staff, memo_id, body.intent, module_answer(request, body)
    )
    for memo in done.closed:
        background.add_task(
            memos_push.notify,
            staff.tenant_id,
            memo.memo_id,
            memo.user_ids,
            memos_banquet_event.push_text(done.kind, memo),
            url=card_href(staff, memo.memo_id),
        )
    href = f"{card_href(staff, done.memo_ids[0])}/edit" if done.memo_ids else None
    return {"status": done.kind.value, "href": href or card_href(staff, memo_id)}


@router.post("/banquets/standards", summary="Предложить версию стандарта банкета (spec 0117 §6)")
async def propose(
    request: Request, body: StandardBody, background: BackgroundTasks
) -> dict[str, str]:
    staff, config = await _actor(request)
    standard_id = await memos_api.propose_standard(staff, body.rules)
    approver = config.memo_banquets.standard_approver_id
    if approver is not None and approver != staff.user_id:
        background.add_task(
            memos_push.notify,
            staff.tenant_id,
            standard_id,
            [approver],
            btexts.PUSH_STANDARD,
            url=f"{base_path(staff.tenant_slug)}/{memos.BANQUETS_TAB}",
        )
    return {"id": str(standard_id)}


@router.post("/banquets/standards/{standard_id:uuid}/begin", summary="«Утвердить» стандарт: окно")
async def begin(request: Request, standard_id: uuid.UUID, body: BeginBody) -> dict[str, str | None]:
    del body
    staff, _ = await _actor(request)
    started = await memos_api.begin_standard_approval(staff, standard_id)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post(
    "/banquets/standards/{standard_id:uuid}/complete",
    summary="«Утвердить» стандарт: ключ или пароль",
)
async def complete(request: Request, standard_id: uuid.UUID, body: CompleteBody) -> dict[str, str]:
    staff, _ = await _actor(request)
    await memos_api.complete_standard_approval(staff, standard_id, module_answer(request, body))
    return {"status": "approved"}


@router.post("/templates/banquets", summary="«Порядки подписи» записок банкета (spec 0117 §3)")
async def save_settings(request: Request, body: BanquetSettingsInput) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    config = await memos.require_section(staff)
    if not config.memo_payout_routes_enabled:
        raise HTTPException(status_code=404)
    await require_grant_password(request, staff, body.password)
    await memos_api.save_banquet_routes(staff, body)
    return {"ok": True}
