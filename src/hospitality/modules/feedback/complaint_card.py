"""Карточка дела: завести, заменить срочной, сдвинуть (spec 0119 §2, §4).

Дело пишется раньше карточки и уже несёт её id (Р-3 spec 0038), поэтому сбой карточки
жалобу не теряет: `settle_card` дозаводит её при повторе отправки и при любом действии с
делом. Все функции работают под блокировкой строки дела у вызывающего — двух карточек у
дела не бывает.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.feedback.complaint_access import (
    ERR_COMPLAINT_CARD_FAILED,
    load_complaints_config,
    not_found,
)
from hospitality.modules.feedback.models import Complaint
from hospitality.modules.requests import api as requests_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def lock_complaint(session: AsyncSession, complaint_id: uuid.UUID) -> Complaint:
    """Дело под `FOR UPDATE`; нет у отеля — ERR-COMPLAINT-002."""
    row = await session.scalar(
        select(Complaint).where(Complaint.id == complaint_id).with_for_update()
    )
    if row is None:
        raise not_found()
    return row


def demand_urgent_card(row: Complaint) -> None:
    """Делу нужна новая срочная карточка: срочность ставится только при создании заявки.

    Прежняя карточка ещё не заведена — менять нечего, она сразу будет срочной.
    """
    row.card_urgent = True
    if row.card_created:
        row.replaced_card_id = row.card_request_id
        row.card_request_id = uuid.uuid4()
        row.card_created = False


async def settle_card(
    row: Complaint, *, acting_user: requests_api.ActingUser | None = None
) -> requests_api.ServiceRequestRead:
    """Карточка дела; ещё не заведена — завести, прежнюю снять с очереди.

    Сбой — ERR-COMPLAINT-006 (503) и лог ERROR без слов гостя: у `IntegrityError` в тексте
    параметры SQL. Дело остаётся: следующий вызов начнёт с того же id карточки.
    """
    if row.card_created:
        return await requests_api.get_request(row.card_request_id)
    try:
        card = await requests_api.open_complaint_card(
            row.card_request_id,
            category_id=await _service_category_id(),
            complaint_number=row.number,
            room_number=row.room_number,
            is_urgent=row.card_urgent,
            guest_wants_person=row.wants_person,
            acting_user=acting_user,
            replaces=row.replaced_card_id,
        )
    except Exception as error:
        logger.error(
            "complaint_card_failed",
            error_code=ERR_COMPLAINT_CARD_FAILED,
            cause=error.code if isinstance(error, AppError) else "unexpected",
            error_type=type(error).__name__,
            complaint_id=str(row.id),
        )
        raise AppError(
            code=ERR_COMPLAINT_CARD_FAILED,
            message=f"Complaint {row.id} is saved, but staff are not notified yet",
            status_code=503,
        ) from None
    row.card_created = True
    row.replaced_card_id = None
    return card


async def close_card(
    row: Complaint,
    card: requests_api.ServiceRequestRead,
    status: requests_api.RequestStatus,
    *,
    acting_user: requests_api.ActingUser,
    cancel_reason: requests_api.CancelReason | None = None,
    resolution_note: str | None = None,
) -> None:
    """Закрыть карточку открытого дела; невзятую перед «Готово» — взять (карта переходов).

    Карточка уже в этом статусе — прошлый раз она закрылась, а запись дела нет: повтор
    доводит дело (канон Н-1 `table_booking.answers`).
    """
    if card.status is status:
        return
    if status is requests_api.RequestStatus.DONE and card.status is requests_api.RequestStatus.NEW:
        await requests_api.move_complaint_card(
            row.card_request_id, requests_api.RequestStatus.IN_PROGRESS, acting_user=acting_user
        )
    await requests_api.move_complaint_card(
        row.card_request_id,
        status,
        acting_user=acting_user,
        cancel_reason=cancel_reason,
        resolution_note=resolution_note,
    )


async def _service_category_id() -> uuid.UUID:
    """Id службы жалоб; ключа нет или службу удалили руками — ERR-REQUESTS-001."""
    service_key = (await load_complaints_config()).service_key
    for category in await requests_api.list_categories():
        if category.key == service_key:
            return category.id
    raise AppError(
        code=requests_api.ERR_REQUESTS_CATEGORY_NOT_FOUND,
        message="Complaints service not found",
        status_code=404,
    )
