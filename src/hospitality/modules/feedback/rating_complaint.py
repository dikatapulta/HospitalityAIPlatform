"""Палец вниз при включённых жалобах — дело, а не карточка «Гость недоволен» (spec 0119 §2).

Комментарий гостя — слова в том же деле; закрыли его раньше — новое дело. Ключи отправки
выводятся из оценённой заявки, поэтому двойное касание и повтор после сбоя карточки дают
то же дело. Служба дела — служба оценённой заявки, сама она — заявка при деле.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.modules.feedback.complaint_access import load_complaints_config
from hospitality.modules.feedback.complaint_schemas import ComplaintCreate
from hospitality.modules.feedback.complaints import open_complaint
from hospitality.modules.feedback.models import Complaint, ComplaintSource
from hospitality.modules.requests import api as requests_api
from hospitality.shared.db import session_scope


async def rating_goes_to_complaint(request_id: uuid.UUID, *, has_card: bool) -> bool:
    """Ведёт ли эту оценку дело, а не карточка.

    Дело уже есть — да, пока оно открыто или жалобы включены. Дела нет: карточка заведена
    до включения — комментарий идёт в неё; карточки нет — решает настройка.
    """
    is_enabled = (await load_complaints_config()).enabled
    async with session_scope() as session:
        found = (
            await session.execute(
                select(Complaint.closed_at).where(Complaint.client_key == _rating_key(request_id))
            )
        ).one_or_none()
    if found is None:
        return is_enabled and not has_card
    return is_enabled or found.closed_at is None


async def open_for_rating(
    rated: requests_api.ServiceRequestRead, *, comment: str | None
) -> uuid.UUID:
    """Дело по оценке или комментарий в него; вернуть id карточки. Ошибки — наружу."""
    rating_key = _rating_key(rated.id)
    complaint = await open_complaint(
        ComplaintCreate(
            source=ComplaintSource.RATING,
            client_key=f"rating-comment:{rated.id}" if comment else rating_key,
            continues_key=rating_key if comment else None,
            text=comment,
            language=rated.guest_language,
            room_number=rated.room_number,
            room_confirmed=True,
            category_id=rated.category_id,
            stay_id=rated.stay_id,
            request_id=rated.id,
        )
    )
    return complaint.card_request_id


def _rating_key(request_id: uuid.UUID) -> str:
    return f"rating:{request_id}"
