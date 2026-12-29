"""JSON-действия карточки «Анкета до заезда» (spec 0104 §5, #1555); зовёт `prearrival_form.js`.

Право — служба ресепшена любого уровня за CSRF-щитом `require_json_same_origin`; менеджеру без
неё — 404, остальным — 403, как у страницы «Заселение». Анкета у отеля выключена — 404
ERR-PREARRIVAL-010, ответов уже нет — 409 ERR-PREARRIVAL-011, гость отправил её заново — 409
ERR-PREARRIVAL-012: сотрудник видел не то, что лежит в базе, и смотрит ещё раз.

«Показать данные» (`document`) пишет строку журнала изменений и отдаёт поля вместе с хэшем
показанного; его несут «Не совпадает — удалить» (`discard`) и «Сверено с документом и внесено в
Opera» — окно подтверждения действия под именем (`static/memo_confirm.js`): `begin` отдаёт
вызов, `complete` принимает ключ устройства или пароль, стирает ответы и пишет квитанцию.
В логах — id приглашения и сотрудника; данных гостя нет.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.prearrival import api as prearrival_api
from hospitality.platform import staff_auth, staff_confirm
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.clientip import client_ip
from hospitality.staff_portal import browser, prearrival_forms
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer

router = APIRouter(prefix="/{tenant_slug}/api/checkin/forms/{invite_id}", tags=["staff-portal"])

_reception: Final = staff_auth.require_role(StaffRole.MANAGER, or_reception=True)

_Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ShownBody(BaseModel):
    """Хэш того, что сотрудник видел: действие относится к этим ответам, а не к новым."""

    model_config = ConfigDict(extra="forbid")

    shown_sha256: _Sha256


class TransferIntent(BaseModel):
    """«Сверено с документом и внесено в Opera»."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["transfer"] = "transfer"
    shown_sha256: _Sha256


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: TransferIntent


class CompleteBody(ConfirmAnswer):
    intent: TransferIntent


class ShownDocumentView(BaseModel):
    fields: dict[str, str]
    shown_sha256: str


async def _desk(request: Request) -> StaffContext:
    browser.require_json_same_origin(request)
    staff = await _reception(request)
    if not prearrival_forms.can_open(staff):
        raise HTTPException(status_code=404)
    return staff


@router.post("/reviewed", summary="Анкета до заезда: «Просмотрено» (spec 0104 §5)")
async def review_form(request: Request, invite_id: uuid.UUID, body: ShownBody) -> dict[str, str]:
    staff = await _desk(request)
    await prearrival_api.mark_form_reviewed(
        invite_id, shown_sha256=body.shown_sha256, actor_user_id=staff.user_id
    )
    return {"status": "reviewed"}


@router.post("/document", summary="Анкета до заезда: «Показать данные» — со строкой журнала")
async def show_document(request: Request, invite_id: uuid.UUID) -> ShownDocumentView:
    staff = await _desk(request)
    shown = await prearrival_api.show_form_document(invite_id, actor=staff.actor())
    return ShownDocumentView(
        fields=prearrival_forms.document_values(shown.document),
        shown_sha256=shown.content_sha256,
    )


@router.post("/discard", summary="Анкета до заезда: «Не совпадает с документом — удалить»")
async def discard_form(request: Request, invite_id: uuid.UUID, body: ShownBody) -> dict[str, str]:
    staff = await _desk(request)
    await prearrival_api.require_shown_form(invite_id, body.shown_sha256)
    await prearrival_api.discard_pre_registration(
        invite_id, shown_sha256=body.shown_sha256, actor_user_id=staff.user_id
    )
    return {"status": "discarded"}


@router.post("/begin", summary="Анкета до заезда: «Сверено и внесено» — окно подтверждения")
async def begin_transfer(
    request: Request, invite_id: uuid.UUID, body: BeginBody
) -> dict[str, str | None]:
    staff = await _desk(request)
    shown_sha256 = body.intent.shown_sha256
    await prearrival_api.require_shown_form(invite_id, shown_sha256)
    started = await staff_confirm.begin_confirmation(
        staff, prearrival_api.transfer_subject(invite_id, shown_sha256)
    )
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/complete", summary="Анкета до заезда: «Сверено и внесено» — ключ или пароль")
async def complete_transfer(
    request: Request, invite_id: uuid.UUID, body: CompleteBody
) -> dict[str, str]:
    staff = await _desk(request)
    shown_sha256 = body.intent.shown_sha256
    await prearrival_api.require_shown_form(invite_id, shown_sha256)
    subject = prearrival_api.transfer_subject(invite_id, shown_sha256)
    if body.credential is not None:
        proof = await staff_confirm.confirm_with_passkey(
            staff, subject, challenge_id=body.challenge_id, credential_json=body.credential
        )
    else:
        assert body.password is not None  # валидатор: ровно одно из двух
        proof = await staff_confirm.confirm_with_password(
            staff,
            subject,
            challenge_id=body.challenge_id,
            password=body.password,
            client_ip=client_ip(request),
            device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
        )
    await prearrival_api.transfer_pre_registration(
        invite_id, shown_sha256=shown_sha256, actor_user_id=staff.user_id, proof=proof
    )
    return {"status": "transferred"}
