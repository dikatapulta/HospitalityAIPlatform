"""JSON-действия экрана «Касса» (spec 0103 §4, #1561); зовёт `static/handover.js`.

Право — служба ресепшена любого уровня и менеджер (`require_role(MANAGER, or_reception=True)`)
за CSRF-щитом `require_json_same_origin`; раздел, старшинство и состояние передачи проверяет
модуль `shift_handover`: раздел выключен — 404 ERR-HANDOVER-001, передача изменилась — 409
ERR-HANDOVER-002, поля нет на бланке — 422 ERR-HANDOVER-003, значение не принято — 422
ERR-HANDOVER-004, не старший — 403 ERR-HANDOVER-005. Исправление после закрытия — окно
подтверждения действия под именем, тот же путь, что у закрытия месяца табеля
(`timesheet_month_api.py`, `static/memo_confirm.js`): `begin` отдаёт вызов, `complete`
принимает ключ устройства или пароль. Тем же окном подписывают смену в своей сессии
(намерение `sign`, spec 0103 §6, #1564): номер редакции, которую человек видел, и замечание
принимающего. Подпись коллеги на общем экране (`sign_here`, #1565) — тот же путь, но только
паролем подписанта; уведомление ему — после ответа, а не записалось — до него. В логах — id,
без сумм и имён.
"""

from __future__ import annotations

import uuid
from datetime import date
from functools import partial
from typing import Annotated, Any, Final, Literal, Self

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.clientip import client_ip
from hospitality.staff_portal import browser, handover_cash, handover_colleague
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer

router = APIRouter(prefix="/{tenant_slug}/api/handover", tags=["staff-portal"])

_reception: Final = staff_auth.require_role(StaffRole.MANAGER, or_reception=True)


async def _staff(request: Request) -> StaffContext:
    browser.require_json_same_origin(request)
    return await _reception(request)


class ReopenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=300)


class PaperBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shift_date: date
    shift_key: str = Field(min_length=1, max_length=16)


class CorrectIntent(BaseModel):
    """«Исправить после закрытия» — с причиной: она идёт в окно и обратно в `complete`."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["correct"] = "correct"
    reason: str = Field(min_length=1, max_length=300)


class SignIntent(BaseModel):
    """Подпись смены в своей сессии: редакция, которую подписант видел, и замечание."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["sign"] = "sign"
    revision: int = Field(ge=1)
    remark: str = Field(default="", max_length=handover_api.MAX_REMARK_CHARS)


class SignHereIntent(BaseModel):
    """«Подписать здесь паролем» (#1565): подписант — не вошедший, а выбранный из состава."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["sign_here"] = "sign_here"
    signer: uuid.UUID
    revision: int = Field(ge=1)
    remark: str = Field(default="", max_length=handover_api.MAX_REMARK_CHARS)


Intent = Annotated[CorrectIntent | SignIntent | SignHereIntent, Field(discriminator="kind")]


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Intent


class CompleteBody(ConfirmAnswer):
    intent: Intent

    @model_validator(mode="after")
    def _colleague_only_by_password(self) -> Self:
        if isinstance(self.intent, SignHereIntent) and self.password is None:
            raise ValueError("sign_here is confirmed by password only")
        return self


def _status(handover: handover_api.HandoverRead) -> dict[str, str]:
    return {"status": handover.status.value}


@router.post("/{handover_id}/fields", summary="Касса: одно поле черновика (spec 0103 §4)")
async def save_handover_field(
    request: Request, handover_id: uuid.UUID, body: handover_api.FieldChange
) -> dict[str, Any]:
    staff = await _staff(request)
    handover = await handover_api.save_field(staff, handover_id, body)
    return handover_cash.cells_payload(handover)


@router.post("/{handover_id}/freeze", summary="Касса: «Зафиксировать и напечатать»")
async def freeze_handover(request: Request, handover_id: uuid.UUID) -> dict[str, str]:
    return _status(await handover_api.freeze(await _staff(request), handover_id))


@router.post("/{handover_id}/reopen", summary="Касса: «Исправить» до закрытия")
async def reopen_handover(
    request: Request, handover_id: uuid.UUID, body: ReopenBody
) -> dict[str, str]:
    return _status(await handover_api.reopen(await _staff(request), handover_id, body.reason))


@router.post("/{handover_id}/signed-on-paper", summary="Касса: «Подписано на бумаге»")
async def sign_handover_on_paper(request: Request, handover_id: uuid.UUID) -> dict[str, str]:
    return _status(await handover_api.sign_on_paper(await _staff(request), handover_id))


@router.post("/paper", summary="Касса: «Передана на бумаге» (старший)")
async def pass_handover_on_paper(request: Request, body: PaperBody) -> dict[str, str]:
    staff = await _staff(request)
    return _status(await handover_api.pass_on_paper(staff, body.shift_date, body.shift_key))


@router.post("/{handover_id}/begin", summary="Касса: исправление или подпись смены — окно")
async def begin_handover_correction(
    request: Request, handover_id: uuid.UUID, body: BeginBody
) -> dict[str, str | None]:
    staff = await _staff(request)
    if isinstance(body.intent, SignIntent):
        intent = body.intent
        started = await handover_api.begin_signature(
            staff, handover_id, intent.revision, intent.remark
        )
    elif isinstance(body.intent, SignHereIntent):
        here = body.intent
        started = await handover_api.begin_colleague_signature(
            staff, handover_id, here.signer, here.revision, here.remark
        )
    else:
        started = await handover_api.begin_correction(staff, handover_id)  # причину — `complete`
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{handover_id}/complete", summary="Касса: исправление или подпись — ключ, пароль")
async def complete_handover_correction(
    request: Request, handover_id: uuid.UUID, body: CompleteBody, background: BackgroundTasks
) -> dict[str, str]:
    staff = await _staff(request)
    if isinstance(body.intent, SignHereIntent):
        here = body.intent
        assert body.password is not None  # валидатор тела
        signed = await handover_api.complete_colleague_signature(
            staff,
            handover_id,
            here.signer,
            here.revision,
            here.remark,
            challenge_id=body.challenge_id,
            password=body.password,
            unrecorded=partial(handover_colleague.notify_signature_unrecorded, staff, here.signer),
        )
        background.add_task(handover_colleague.notify_signature, staff, here.signer, signed)
        return _status(signed)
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
    if isinstance(body.intent, SignIntent):
        handover = await handover_api.complete_signature(
            staff, handover_id, body.intent.revision, body.intent.remark, answer
        )
    else:
        handover = await handover_api.complete_correction(
            staff, handover_id, body.intent.reason, answer
        )
    return _status(handover)
