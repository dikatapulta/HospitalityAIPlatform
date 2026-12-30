"""Сотрудник ведёт дело, гость отвечает на вопрос после итога (spec 0119 §4, §5).

Каждое действие — под блокировкой строки дела и вместе со сменой карточки: переход заявки
коммитится раньше записи дела, поэтому упавшая запись доводится повтором того же действия
(`complaint_card.close_card`). Состояние проверяется по карточке, право — первым.
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.modules.feedback.complaint_access import (
    ensure_reads_complaints,
    not_applicable,
    not_found,
)
from hospitality.modules.feedback.complaint_card import (
    close_card,
    demand_urgent_card,
    lock_complaint,
    settle_card,
)
from hospitality.modules.feedback.complaint_read import read_complaint, state_of
from hospitality.modules.feedback.complaint_schemas import (
    ComplaintCancelReason,
    ComplaintRead,
    ComplaintStaff,
    ComplaintState,
    ComplaintUpdate,
)
from hospitality.modules.feedback.complaints import link_in, masked
from hospitality.modules.feedback.events import ComplaintResolved
from hospitality.modules.feedback.models import Complaint, ComplaintAnswer, ComplaintSeverity
from hospitality.modules.feedback.severity import SERIOUS_CAUSES
from hospitality.modules.feedback.slots import feedback_slot
from hospitality.modules.requests import api as requests_api
from hospitality.platform.staff_actions import StaffAction, StaffActionRecord, record_staff_action
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Причина отмены карточки: дубль — своя, ошибка — «другое» с этим примечанием персоналу.
_MISTAKE_NOTE: Final = "Дело открыто по ошибке"


@feedback_slot()
async def take_complaint(complaint_id: uuid.UUID, *, by: ComplaintStaff) -> ComplaintRead:
    """«Взять»: только новое дело, иначе ERR-COMPLAINT-003."""
    await ensure_reads_complaints(by)
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        card = await settle_card(row)
        if state_of(row, card) is not ComplaintState.NEW:
            raise not_applicable(complaint_id, "already taken or closed")
        await requests_api.move_complaint_card(
            card.id, requests_api.RequestStatus.IN_PROGRESS, acting_user=by.actor
        )
        row.taken_at = row.taken_at or utc_now()
    logger.info("complaint_taken", complaint_id=str(complaint_id))
    return await read_complaint(complaint_id)


@feedback_slot()
async def update_complaint(
    complaint_id: uuid.UUID, data: ComplaintUpdate, *, by: ComplaintStaff
) -> ComplaintRead:
    """Причина, служба, тяжесть и меры открытого дела; закрытое — ERR-COMPLAINT-003.

    Тяжесть человек меняет в обе стороны — со строкой журнала изменений. Причина из
    серьёзных поднимает её сама, если тяжесть не названа. Подняли — дело снова «новое» со
    срочной карточкой: иначе менеджеру не прозвучит. Понизили — карточка прежняя.
    """
    await ensure_reads_complaints(by)
    categories = {category.id: category for category in await requests_api.list_categories()}
    if data.category_id is not None and data.category_id not in categories:
        raise AppError(
            code=requests_api.ERR_REQUESTS_CATEGORY_NOT_FOUND,
            message="Request category not found",
            status_code=404,
        )
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        if row.closed_at is not None:
            raise not_applicable(complaint_id, "already closed")
        card = await settle_card(row)
        severity = _changed_severity(row, data)
        if data.cause is not None:
            row.cause = data.cause
        if "category_id" in data.model_fields_set:
            row.category_id = data.category_id
        if "measures" in data.model_fields_set:
            row.measures = masked(data.measures)
        if severity is not None:
            row.severity = severity
            service = categories.get(card.category_id)
            record = StaffActionRecord(
                action=StaffAction.COMPLAINT_SEVERITY_CHANGED,
                request_id=card.id,
                request_daily_number=card.daily_number,
                request_service_day=card.service_day,
                category_name=service.name if service is not None else None,
                category_id=card.category_id,
                room_number=card.room_number,
            )
            record_staff_action(session, by.actor, record)
        if severity is ComplaintSeverity.SERIOUS:
            demand_urgent_card(row)
    if severity is not None:
        logger.info(
            "complaint_severity_changed", complaint_id=str(complaint_id), severity=severity.value
        )
    await _settle(complaint_id)
    return await read_complaint(complaint_id)


@feedback_slot()
async def resolve_complaint(
    complaint_id: uuid.UUID,
    *,
    outcome: str,
    measures: str | None = None,
    by: ComplaintStaff,
) -> ComplaintRead:
    """Закрыть дело мерами и итогом и опубликовать `complaint.resolved`.

    `measures` None — остаются записанные раньше. Без мер, без итога или закрытое дело —
    ERR-COMPLAINT-003. Невзятое дело берёт тот же сотрудник. Прежний ответ гостя снимается:
    после нового итога его спросят заново.
    """
    await ensure_reads_complaints(by)
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        if row.closed_at is not None:
            raise not_applicable(complaint_id, "already closed")
        new_measures = masked(measures) if measures is not None else row.measures
        new_outcome = masked(outcome)
        if new_measures is None or new_outcome is None:
            raise not_applicable(complaint_id, "measures and outcome are required")
        card = await settle_card(row)
        await close_card(row, card, requests_api.RequestStatus.DONE, acting_user=by.actor)
        now = utc_now()
        row.measures, row.outcome = new_measures, new_outcome
        row.taken_at = row.taken_at or now
        row.closed_at = now
        row.guest_answer, row.answered_at = None, None
        row.wants_person = False  # с гостем говорили; «не решено» позовёт менеджера заново
        await publish(session, ComplaintResolved(complaint_id=complaint_id))
        source, cause, severity = row.source.value, row.cause.value, row.severity.value
    logger.info(
        "complaint_resolved",
        complaint_id=str(complaint_id),
        source=source,
        cause=cause,
        severity=severity,
    )
    return await read_complaint(complaint_id)


@feedback_slot()
async def cancel_complaint(
    complaint_id: uuid.UUID, reason: ComplaintCancelReason, *, by: ComplaintStaff
) -> ComplaintRead:
    """Снять дубль или ошибку; закрытое — ERR-COMPLAINT-003. Гостя не спрашивают."""
    await ensure_reads_complaints(by)
    is_duplicate = reason is ComplaintCancelReason.DUPLICATE
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        if row.closed_at is not None:
            raise not_applicable(complaint_id, "already closed")
        await close_card(
            row,
            await settle_card(row),
            requests_api.RequestStatus.CANCELLED,
            acting_user=by.actor,
            cancel_reason=(
                requests_api.CancelReason.DUPLICATE
                if is_duplicate
                else requests_api.CancelReason.OTHER
            ),
            resolution_note=None if is_duplicate else _MISTAKE_NOTE,
        )
        row.closed_at = utc_now()
    logger.info("complaint_cancelled", complaint_id=str(complaint_id), reason=reason.value)
    return await read_complaint(complaint_id)


@feedback_slot()
async def record_guest_answer(
    complaint_id: uuid.UUID,
    answer: ComplaintAnswer,
    *,
    stay_id: uuid.UUID | None = None,
    by: ComplaintStaff | None = None,
) -> ComplaintRead:
    """Ответ на «Сейчас всё хорошо?»: гость (`stay_id` его сессии) или сотрудник (`by`).

    «Не решено» открывает дело заново: итог снят, карточка новая и срочная — возврат
    закрытой заявки живёт сутки (spec 0080), а гость отвечает и позже. Повтор того же
    ответа — без второй карточки (P-8). Дело не закрыто итогом или уже есть другой ответ —
    ERR-COMPLAINT-003; «нет ответа» гостю не мешает ответить потом. Чужое проживание —
    ERR-COMPLAINT-002.
    """
    if (stay_id is None) == (by is None) or (by is None and answer is ComplaintAnswer.NO_ANSWER):
        raise ValueError("an answer comes from a guest stay or from staff")
    if by is not None:
        await ensure_reads_complaints(by)
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        if stay_id is not None and row.stay_id != stay_id:
            raise not_found()
        repeated = row.guest_answer is answer
        if not repeated:
            card = await settle_card(row)
            if state_of(row, card) is not ComplaintState.RESOLVED or row.guest_answer not in (
                None,
                ComplaintAnswer.NO_ANSWER,
            ):
                raise not_applicable(complaint_id, "not resolved yet or already answered")
            row.guest_answer, row.answered_at = answer, utc_now()
            if answer is ComplaintAnswer.NOT_RESOLVED:
                row.closed_at, row.outcome = None, None
                demand_urgent_card(row)
    if not repeated:
        logger.info(
            "complaint_answered",
            complaint_id=str(complaint_id),
            answer=answer.value,
            by_guest=by is None,
        )
    await _settle(complaint_id)
    return await read_complaint(complaint_id)


@feedback_slot()
async def link_request(complaint_id: uuid.UUID, request_id: uuid.UUID) -> None:
    """Привязать заявку на починку; повтор — без изменений. Право на дело проверил
    вызывающий; нет дела — ERR-COMPLAINT-002, нет заявки — ERR-REQUESTS-002."""
    await requests_api.get_request(request_id)
    async with session_scope() as session:
        await lock_complaint(session, complaint_id)
        await link_in(session, complaint_id, request_id)


async def _settle(complaint_id: uuid.UUID) -> None:
    """Завести новую карточку после записи дела: сбой её не откатывает."""
    async with session_scope() as session:
        await settle_card(await lock_complaint(session, complaint_id))


def _changed_severity(row: Complaint, data: ComplaintUpdate) -> ComplaintSeverity | None:
    """Новая тяжесть или None — не меняется."""
    wanted = data.severity
    if wanted is None and data.cause is not None and data.cause is not row.cause:
        wanted = ComplaintSeverity.SERIOUS if data.cause in SERIOUS_CAUSES else None
    return wanted if wanted is not row.severity else None
