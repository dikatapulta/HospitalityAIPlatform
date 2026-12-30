"""JSON-действия вкладки «Хвосты» (spec 0103 §5, #1562); зовёт `static/handover_tails.js`.

Право — служба ресепшена любого уровня и менеджер (`require_role(MANAGER, or_reception=True)`)
за CSRF-щитом `require_json_same_origin`, как у кассы (`handover_cash_api.py`); раздел,
старшинство и состояние хвоста проверяет модуль `shift_handover`: раздел выключен или хвоста
нет — 404 ERR-HANDOVER-001, хвост уже закрыт или изменился — 409 ERR-HANDOVER-002, поля нет —
422 ERR-HANDOVER-003, значение не принято — 422 ERR-HANDOVER-004, не старший — 403
ERR-HANDOVER-005. «Возвращено гостю», «Списано» и «Внесено по ошибке» у хвоста с суммой —
окно подтверждения действия под именем (`static/memo_confirm.js`): `begin` отдаёт вызов,
`complete` принимает ключ устройства или пароль и отвечает ещё и `status`: по нему окно узнаёт,
что закрытие прошло, и страница перечитывается. Возврат, который подтверждает коллега на
общем экране (намерение `return_here`, §6, #1565), — тот же путь, но только паролем выдавшего
деньги; уведомление ему — после ответа, а не записалось — до него. В логах — id, без номеров,
сумм и текста.
"""

from __future__ import annotations

import uuid
from functools import partial
from typing import Annotated, Final, Literal, Self

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.clientip import client_ip
from hospitality.staff_portal import browser, handover_colleague
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer

router = APIRouter(prefix="/{tenant_slug}/api/handover/tails", tags=["staff-portal"])

_reception: Final = staff_auth.require_role(StaffRole.MANAGER, or_reception=True)


async def _staff(request: Request) -> StaffContext:
    browser.require_json_same_origin(request)
    return await _reception(request)


class CloseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: handover_api.TailOutcome


class CloseIntent(BaseModel):
    """Закрытие с подтверждением: исход идёт в окно и обратно в `complete`."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["close"] = "close"
    outcome: handover_api.TailOutcome


class ReturnHereIntent(BaseModel):
    """«Возвращено гостю» паролем коллеги, который выдал деньги (#1565)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["return_here"] = "return_here"
    signer: uuid.UUID


Intent = Annotated[CloseIntent | ReturnHereIntent, Field(discriminator="kind")]


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Intent


class CompleteBody(ConfirmAnswer):
    intent: Intent

    @model_validator(mode="after")
    def _colleague_only_by_password(self) -> Self:
        if isinstance(self.intent, ReturnHereIntent) and self.password is None:
            raise ValueError("return_here is confirmed by password only")
        return self


def _state(tail: handover_api.TailRead) -> dict[str, str | None]:
    return {"id": str(tail.id), "outcome": tail.outcome.value if tail.outcome else None}


@router.post("", summary="Хвосты: записать хвост (spec 0103 §5)")
async def open_shift_tail(request: Request, body: handover_api.TailInput) -> dict[str, str | None]:
    return _state(await handover_api.open_tail(await _staff(request), body))


@router.post("/{tail_id}/fields", summary="Хвосты: одно поле открытого хвоста")
async def change_shift_tail(
    request: Request, tail_id: uuid.UUID, body: handover_api.TailChange
) -> dict[str, str | None]:
    return _state(await handover_api.change_tail(await _staff(request), tail_id, body))


@router.post("/{tail_id}/notes", summary="Хвосты: примечание")
async def note_shift_tail(
    request: Request, tail_id: uuid.UUID, body: handover_api.TailNote
) -> dict[str, str | None]:
    return _state(await handover_api.add_note(await _staff(request), tail_id, body))


@router.post("/{tail_id}/close", summary="Хвосты: закрыть без подтверждения")
async def close_shift_tail(
    request: Request, tail_id: uuid.UUID, body: CloseBody
) -> dict[str, str | None]:
    staff = await _staff(request)
    return _state(await handover_api.close_tail(staff, tail_id, body.outcome))


@router.post("/{tail_id}/reopen", summary="Хвосты: открыть заново")
async def reopen_shift_tail(request: Request, tail_id: uuid.UUID) -> dict[str, str | None]:
    return _state(await handover_api.reopen_tail(await _staff(request), tail_id))


@router.post("/{tail_id}/erase-text", summary="Хвосты: стереть текст по обращению гостя")
async def erase_shift_tail_text(request: Request, tail_id: uuid.UUID) -> dict[str, str | None]:
    return _state(await handover_api.erase_tail_text(await _staff(request), tail_id))


@router.post("/{tail_id}/begin", summary="Хвосты: закрытие с подтверждением — окно")
async def begin_shift_tail_close(
    request: Request, tail_id: uuid.UUID, body: BeginBody
) -> dict[str, str | None]:
    staff = await _staff(request)
    if isinstance(body.intent, ReturnHereIntent):
        started = await handover_api.begin_colleague_return(staff, tail_id, body.intent.signer)
    else:
        started = await handover_api.begin_tail_close(staff, tail_id, body.intent.outcome)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{tail_id}/complete", summary="Хвосты: закрытие — ключ или пароль")
async def complete_shift_tail_close(
    request: Request, tail_id: uuid.UUID, body: CompleteBody, background: BackgroundTasks
) -> dict[str, str | None]:
    staff = await _staff(request)
    if isinstance(body.intent, ReturnHereIntent):
        signer = body.intent.signer
        assert body.password is not None  # валидатор тела
        returned = await handover_api.complete_colleague_return(
            staff,
            tail_id,
            signer,
            challenge_id=body.challenge_id,
            password=body.password,
            unrecorded=partial(handover_colleague.notify_return, staff, signer, recorded=False),
        )
        background.add_task(handover_colleague.notify_return, staff, signer)
        return {**_state(returned), "status": "closed"}
    answer: handover_api.PasskeyAnswer | handover_api.PasswordAnswer
    if body.credential is not None:
        answer = handover_api.PasskeyAnswer(
            challenge_id=body.challenge_id, credential_json=body.credential
        )
    else:
        assert body.password is not None  # валидатор: ровно одно из двух
        answer = handover_api.PasswordAnswer(
            challenge_id=body.challenge_id,
            password=body.password,
            client_ip=client_ip(request),
            device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
        )
    tail = await handover_api.complete_tail_close(staff, tail_id, body.intent.outcome, answer)
    return {**_state(tail), "status": "closed"}
