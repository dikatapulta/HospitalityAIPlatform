"""JSON-действия раздела «Жалобы» (spec 0119 §3, §4, §7; #1938): записать, взять, править,
закрыть, отменить, ответ гостя, заявка в службу.

Канон — `queue_api.py`: CSRF-щит, личность, затем домен. Право читать и вести дело проверяет
домен по `by` (ERR-COMPLAINT-002, 404), а не этот файл. Записать жалобу вправе любой
сотрудник, поэтому ответ «Записать» дела не возвращает: только номер, а ссылку — тому, кто
вправе его открыть. В логах — id, без слов гостя, мер и итога.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import complaint_rights, complaints, entry_limits, queue
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.new_request import ROOM_NUMBER_MAX_LENGTH, SUMMARY_MAX_LENGTH

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/complaints", tags=["staff-portal"])

_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)
_TEXT_MAX: Final = feedback_api.COMPLAINT_TEXT_MAX_CHARS


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class NewComplaintBody(_Body):
    """Форма «Записать жалобу»: обязательны только слова гостя."""

    # Ключ отправки (P-8): повтор той же формы — то же дело.
    client_key: uuid.UUID
    text: str = Field(min_length=1, max_length=_TEXT_MAX)
    room_number: str | None = Field(default=None, max_length=ROOM_NUMBER_MAX_LENGTH)
    place_key: str | None = Field(default=None, max_length=32)
    cause: feedback_api.ComplaintCause = feedback_api.ComplaintCause.OTHER
    category_id: uuid.UUID | None = None
    is_serious: bool = False
    wants_person: bool = False

    @field_validator("room_number", "place_key")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value or None


class RecordedComplaint(BaseModel):
    """Ответ «Записать»: номер дела; `href` — только тому, кто вправе его открыть."""

    number: int
    href: str | None


class ResolveBody(_Body):
    """«Закрыть дело»: без мер или итога откажет домен (ERR-COMPLAINT-003)."""

    measures: str = Field(max_length=_TEXT_MAX)
    outcome: str = Field(max_length=_TEXT_MAX)


class CancelBody(_Body):
    reason: feedback_api.ComplaintCancelReason


class AnswerBody(_Body):
    answer: feedback_api.ComplaintAnswer


class CaseRequestBody(_Body):
    """«Завести заявку в службу»: текст пишет ответственный — слов гостя служба не видит."""

    category_id: uuid.UUID
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_LENGTH)


class Done(BaseModel):
    ok: bool = True


async def _actor(request: Request) -> staff_auth.StaffContext:
    require_json_same_origin(request)
    return await _any_role(request)


@router.post("", summary="Записать жалобу со слов гостя — любой сотрудник (spec 0119 §3)")
async def record_complaint(request: Request, body: NewComplaintBody) -> RecordedComplaint:
    """Предел на учётку — тот же, что у «Новой заявки» (`entry_limits`): ERR-REQUESTS-011."""
    staff = await _actor(request)
    config = await queue.tenant_config(staff)
    await entry_limits.enforce_manual_request_limit(staff)
    case = await feedback_api.open_complaint(
        feedback_api.ComplaintCreate(
            source=feedback_api.ComplaintSource.STAFF,
            client_key=f"staff:{body.client_key}",
            text=body.text,
            room_number=body.room_number,
            place_key=body.place_key,
            cause=body.cause,
            category_id=body.category_id,
            is_serious=body.is_serious,
            wants_person=body.wants_person,
        ),
        acting_user=staff.actor(),
    )
    logger.info("staff.complaint_recorded", complaint_id=str(case.id), user_id=str(staff.user_id))
    reads = complaint_rights.can_read(staff, config)
    return RecordedComplaint(
        number=case.number,
        href=complaint_rights.case_path(staff.tenant_slug, case.id) if reads else None,
    )


@router.post("/{complaint_id}/take", summary="Взять дело")
async def take(request: Request, complaint_id: uuid.UUID) -> Done:
    staff = await _actor(request)
    await feedback_api.take_complaint(complaint_id, by=complaint_rights.reader(staff))
    return Done()


@router.post("/{complaint_id}/update", summary="Причина, служба, тяжесть и меры открытого дела")
async def update(
    request: Request, complaint_id: uuid.UUID, body: feedback_api.ComplaintUpdate
) -> Done:
    """Страница шлёт только изменённые поля: причина из серьёзных поднимает тяжесть сама,
    если её не назвали."""
    staff = await _actor(request)
    await feedback_api.update_complaint(complaint_id, body, by=complaint_rights.reader(staff))
    return Done()


@router.post("/{complaint_id}/resolve", summary="Закрыть дело мерами и итогом")
async def resolve(request: Request, complaint_id: uuid.UUID, body: ResolveBody) -> Done:
    staff = await _actor(request)
    await feedback_api.resolve_complaint(
        complaint_id,
        outcome=body.outcome,
        measures=body.measures,
        by=complaint_rights.reader(staff),
    )
    return Done()


@router.post("/{complaint_id}/cancel", summary="Снять дело: дубль или ошибка")
async def cancel(request: Request, complaint_id: uuid.UUID, body: CancelBody) -> Done:
    staff = await _actor(request)
    await feedback_api.cancel_complaint(
        complaint_id, body.reason, by=complaint_rights.reader(staff)
    )
    return Done()


@router.post("/{complaint_id}/answer", summary="Ответ гостя, который вносит сотрудник")
async def answer(request: Request, complaint_id: uuid.UUID, body: AnswerBody) -> Done:
    staff = await _actor(request)
    await feedback_api.record_guest_answer(
        complaint_id, body.answer, by=complaint_rights.reader(staff)
    )
    return Done()


@router.post("/{complaint_id}/requests", summary="Завести заявку в службу из дела")
async def create_case_request(
    request: Request, complaint_id: uuid.UUID, body: CaseRequestBody
) -> Done:
    """Право на дело — раньше заявки: чужому 404, и заявки нет."""
    staff = await _actor(request)
    case = await feedback_api.get_complaint(complaint_id, by=complaint_rights.reader(staff))
    await entry_limits.enforce_manual_request_limit(staff)
    # Комнаты нет — служба узнаёт место: «Лифт», «Ресторан».
    place = complaints.place_title(case, await queue.tenant_config(staff))
    created = await requests_api.create_request(
        requests_api.ServiceRequestCreate(
            category_id=body.category_id,
            origin=requests_api.ServiceRequestOrigin.STAFF_MANUAL,
            summary=body.summary,
            details=f"Место: {place}" if place else None,
            room_number=case.room_number,
        ),
        acting_user=staff.actor(),
    )
    await feedback_api.link_request(complaint_id, created.id)
    logger.info(
        "staff.complaint_request_created",
        complaint_id=str(complaint_id),
        request_id=str(created.id),
        user_id=str(staff.user_id),
    )
    return Done()
