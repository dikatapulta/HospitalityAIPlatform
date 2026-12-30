"""Чтение дел о жалобах (spec 0119 §4): дело, список, сборка `ComplaintRead`."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.feedback.complaint_access import ensure_reads_complaints, not_found
from hospitality.modules.feedback.complaint_schemas import (
    ComplaintRead,
    ComplaintStaff,
    ComplaintState,
)
from hospitality.modules.feedback.models import Complaint, ComplaintPhoto, ComplaintRequest
from hospitality.modules.requests import api as requests_api
from hospitality.shared.db import session_scope

# Поля ответа, которые лежат в строке дела; остальное — карточка, заявки и фото при деле.
_READ_FROM_ROW = tuple(
    name for name in ComplaintRead.model_fields if name in Complaint.__table__.columns
)


async def get_complaint(complaint_id: uuid.UUID, *, by: ComplaintStaff) -> ComplaintRead:
    """Дело для службы жалоб и менеджера; нет дела или права — ERR-COMPLAINT-002 (404)."""
    await ensure_reads_complaints(by)
    return await read_complaint(complaint_id)


async def list_complaints(
    *, by: ComplaintStaff, is_open: bool, limit: int, offset: int = 0
) -> list[ComplaintRead]:
    """«Открытые» или «Решённые» (и отменённые), новые сверху; нет права — 404, а не пусто."""
    await ensure_reads_complaints(by)
    closed = Complaint.closed_at.is_(None) if is_open else Complaint.closed_at.is_not(None)
    async with session_scope() as session:
        rows = await session.scalars(
            select(Complaint)
            .where(closed)
            .order_by(Complaint.number.desc())
            .limit(limit)
            .offset(offset)
        )
        return await _to_read(session, rows.all())


async def count_open_complaints() -> int:
    """Сколько дел не закрыто — для команды включения (`tools/complaints.py`)."""
    async with session_scope() as session:
        return (
            await session.scalar(
                select(func.count()).select_from(Complaint).where(Complaint.closed_at.is_(None))
            )
            or 0
        )


async def read_complaint(complaint_id: uuid.UUID) -> ComplaintRead:
    """Дело без проверки права — для кода модуля, который её уже сделал."""
    async with session_scope() as session:
        row = await session.get(Complaint, complaint_id)
        if row is None:
            raise not_found()
        return (await _to_read(session, [row]))[0]


def state_of(row: Complaint, card: requests_api.ServiceRequestRead | None) -> ComplaintState:
    """Состояние карточки словами дела.

    Дело без карточки (сбой) — «новое». Карточка закрылась, а запись дела не успела —
    «в работе»: закрытие надо повторить.
    """
    status = requests_api.RequestStatus
    if card is None or (row.closed_at is None and card.status is status.NEW):
        return ComplaintState.NEW
    if row.closed_at is None:
        return ComplaintState.IN_PROGRESS
    return ComplaintState.RESOLVED if card.status is status.DONE else ComplaintState.CANCELLED


async def _to_read(session: AsyncSession, rows: Sequence[Complaint]) -> list[ComplaintRead]:
    if not rows:
        return []
    ids = [row.id for row in rows]
    cards = {
        card.id: card
        for card in await requests_api.list_requests_by_ids([row.card_request_id for row in rows])
    }
    requests: defaultdict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for link in await session.scalars(
        select(ComplaintRequest)
        .where(ComplaintRequest.complaint_id.in_(ids))
        .order_by(ComplaintRequest.created_at, ComplaintRequest.id)
    ):
        requests[link.complaint_id].append(link.request_id)
    photos: defaultdict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for photo in await session.scalars(
        select(ComplaintPhoto)
        .where(ComplaintPhoto.complaint_id.in_(ids))
        .order_by(ComplaintPhoto.created_at, ComplaintPhoto.id)
    ):
        photos[photo.complaint_id].append(photo.file_id)
    result = []
    for row in rows:
        card = cards.get(row.card_request_id)
        result.append(
            ComplaintRead(
                **{name: getattr(row, name) for name in _READ_FROM_ROW},
                state=state_of(row, card),
                taken_by=card.claimed_by_display_name if card is not None else None,
                closed_by=card.closed_by_display_name if card is not None else None,
                request_ids=tuple(requests[row.id]),
                photo_file_ids=tuple(photos[row.id]),
            )
        )
    return result
