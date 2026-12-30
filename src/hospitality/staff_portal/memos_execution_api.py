"""«Исполнено» бухгалтерии и «Порядки подписи» менеджера (spec 0117 §3, §5; #1883, PR 2б).

Канон `memos_ack_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role`, раздел выключен у отеля — 404.
- `POST …/{id}/execution/begin`, `…/complete` — любой уровень: «Исполнено», «Исправить номер»,
  «Снять отметку», «Снять с исполнения» окном подтверждения (`memo_confirm.js` с
  `{id}/execution`), действие `memo_done`, без образца подписи. Кто вправе и когда — модуль
  (`executing.py`): ERR-MEMO-001 — не его шаг, -002 — не то состояние; шаг уже отметил коллега —
  причина `already_marked` с `who` и `when` (день и время по поясу отеля), фразу собирает
  страница: `message` общий обработчик пишет в журнал, `details` — нет. Флаг порядков отметку
  не держит — начатое исполнение доводят и при выключенном.
- `POST …/templates/routes` — менеджер, с паролем того, кто сохраняет (люди на шагах подписывают
  траты и отмечают выдачу денег, как у «Возврата депозита», sec#44): ERR-AUTH-017, бюджет —
  ERR-AUTH-006; флаг `memo_routes_enabled` снят — 404; что можно сохранить — модуль
  (`route_settings.py`), причины — ERR-PLATFORM-002. Ключи, что были на странице (`seen`), здесь
  обязательны: страница, открытая до чужой правки, получит `stale`, а не сотрёт её.
- `POST …/templates/payouts` — порядки выплат (#1894), те же правила; флаг —
  `memo_payout_routes_enabled`.
Пуши (§5) — после ответа (`BackgroundTasks`): номер записки без темы и суммы. В логах — id.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Final

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import RouteKey
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.staff_portal import memos, memos_push
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos import card_href
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer
from hospitality.staff_portal.team_api import require_grant_password

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)
Kind = memos_api.ExecutionKind


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: memos_api.ExecutionIntent


class CompleteBody(ConfirmAnswer):
    intent: memos_api.ExecutionIntent


class RouteSettingsInput(memos_api.PaymentRouteInput):
    """Карточка «Порядки подписи» целиком, ключи шагов на странице и пароль того, кто сохраняет."""

    seen: tuple[RouteKey, ...] = Field(max_length=memos_api.SEEN_PAYMENT_MAX)
    password: str | None = Field(default=None, max_length=256)


class PayoutSettingsInput(memos_api.PayoutRoutesInput):
    """Карточка выплат целиком, ключи на странице и пароль того, кто сохраняет."""

    seen: tuple[RouteKey, ...] = Field(max_length=memos_api.SEEN_PAYOUT_MAX)
    password: str | None = Field(default=None, max_length=256)


async def _actor(request: Request) -> tuple[StaffContext, TenantConfig]:
    """CSRF и личность — до всего; затем раздел у отеля: выключен — 404."""
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    return staff, await memos.require_section(staff)


def _local(error: AppError, config: TenantConfig) -> AppError:
    """Шаг уже отметил коллега — момент отметки словами отеля; кто и когда — только в `details`."""
    detail = (error.details or [{}])[0]
    if detail.get("reason") != "already_marked":
        return error
    moment = datetime.fromisoformat(str(detail["at"])).astimezone(config.tzinfo)
    return AppError(
        code=error.code,
        message=error.message,
        status_code=error.status_code,
        details=[
            {
                "field": detail["field"],
                "reason": "already_marked",
                "who": detail["who"],
                "when": f"{moment:%d.%m} в {moment:%H:%M}",
            }
        ],
    )


def push_executors(
    background: BackgroundTasks,
    staff: StaffContext,
    memo_id: uuid.UUID,
    executor_ids: Collection[uuid.UUID],
    body: str,
) -> None:
    """Пуш людям открытого шага исполнения; вошедшему — нет: страница у него перед глазами."""
    background.add_task(
        memos_push.notify,
        staff.tenant_id,
        memo_id,
        [user_id for user_id in executor_ids if user_id != staff.user_id],
        body,
        url=card_href(staff, memo_id),
    )


def _push(
    background: BackgroundTasks,
    staff: StaffContext,
    memo_id: uuid.UUID,
    done: memos_api.ExecutionOutcome,
) -> None:
    """Автору — о каждой отметке, людям открывшегося шага — что ждём их. Автор сам стоит на
    открывшемся шаге — одно уведомление, второе: метка у записки одна, и новое сменило бы прежнее.
    Исправленный номер шага не открывает — исполнителям нечего делать."""
    opened = done.executor_ids if done.kind is not Kind.CORRECTED else []
    if done.author_id != staff.user_id and done.author_id not in opened:
        text = etexts.PUSH_AUTHOR[done.kind].format(number=done.number, step=done.marked_step_title)
        background.add_task(
            memos_push.notify,
            staff.tenant_id,
            memo_id,
            [done.author_id],
            text,
            url=card_href(staff, memo_id),
        )
    text = etexts.PUSH_REOPENED if done.kind is Kind.REOPENED else etexts.PUSH_EXECUTE
    body = text.format(number=done.number, step=done.step_title)
    push_executors(background, staff, memo_id, opened, body)


@router.post("/{memo_id:uuid}/execution/begin", summary="Отметка исполнения: окно подтверждения")
async def begin(request: Request, memo_id: uuid.UUID, body: BeginBody) -> dict[str, str | None]:
    staff, config = await _actor(request)
    try:
        started = await memos_api.begin_execution(staff, memo_id, body.intent)
    except AppError as error:
        raise _local(error, config) from None
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{memo_id:uuid}/execution/complete", summary="Отметка исполнения: ключ или пароль")
async def complete(
    request: Request, memo_id: uuid.UUID, body: CompleteBody, background: BackgroundTasks
) -> dict[str, str]:
    staff, config = await _actor(request)
    try:
        done = await memos_api.complete_execution(
            staff, memo_id, body.intent, module_answer(request, body)
        )
    except AppError as error:
        raise _local(error, config) from None
    _push(background, staff, memo_id, done)
    return {"status": done.kind.value, "state": done.state.value}


@router.post("/templates/routes", summary="«Порядки подписи» денежной записки (spec 0117 §3)")
async def save_routes(request: Request, body: RouteSettingsInput) -> dict[str, list[str]]:
    """Порядок целиком; ответ — ключи шагов исполнения в порядке строк: экран запомнит новые."""
    require_json_same_origin(request)
    staff = await _manager_role(request)
    config = await memos.require_section(staff)
    if not config.memo_routes_enabled:
        raise HTTPException(status_code=404)
    await require_grant_password(request, staff, body.password)
    chains = await memos_api.save_payment_route(staff, body)
    return {
        "cash": [step.key for step in chains.cash],
        "invoice": [step.key for step in chains.invoice],
    }


@router.post("/templates/payouts", summary="«Порядки подписи» записок о выплатах (spec 0117 §3)")
async def save_payouts(request: Request, body: PayoutSettingsInput) -> dict[str, list[str]]:
    """Все порядки и цепочка выплаты; ответ — их ключи в порядке строк: экран запомнит новые."""
    require_json_same_origin(request)
    staff = await _manager_role(request)
    config = await memos.require_section(staff)
    if not config.memo_payout_routes_enabled:
        raise HTTPException(status_code=404)
    await require_grant_password(request, staff, body.password)
    routes, payroll = await memos_api.save_payout_routes(staff, body)
    return {"routes": [route.key for route in routes], "payroll": [step.key for step in payroll]}
