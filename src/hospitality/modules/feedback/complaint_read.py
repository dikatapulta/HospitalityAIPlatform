"""Чтение дел о жалобах (spec 0119 §4): дело, список, фото, карточки очереди, счёт за день."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.feedback.complaint_access import (
    ensure_reads_complaints,
    load_complaints_config,
    not_found,
    reads_complaints,
)
from hospitality.modules.feedback.complaint_schemas import (
    ComplaintCardRef,
    ComplaintDayCount,
    ComplaintRead,
    ComplaintStaff,
    ComplaintState,
)
from hospitality.modules.feedback.models import Complaint, ComplaintPhoto, ComplaintRequest
from hospitality.modules.requests import api as requests_api
from hospitality.platform.files import StoredFile, read_file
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
        rows = (
            await session.scalars(
                select(Complaint)
                .where(closed)
                .order_by(Complaint.number.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        links = await _links_of(session, rows)
    return await _to_read(rows, links)


async def read_complaint_photo(
    complaint_id: uuid.UUID, file_id: uuid.UUID, *, by: ComplaintStaff
) -> StoredFile:
    """Фото этого дела; нет права, дела или связи — один и тот же ERR-COMPLAINT-002 (404).
    Сбои хранилища — коды узла файлов."""
    await ensure_reads_complaints(by)
    async with session_scope() as session:
        linked = await session.scalar(
            select(ComplaintPhoto.id).where(
                ComplaintPhoto.complaint_id == complaint_id, ComplaintPhoto.file_id == file_id
            )
        )
    if linked is None:
        raise not_found()
    return await read_file(file_id)


async def complaints_of_cards(
    card_ids: Collection[uuid.UUID], *, by: ComplaintStaff
) -> dict[uuid.UUID, ComplaintCardRef]:
    """Дела по карточкам очереди. Право здесь не отказ: карточку видит и ресепшен, ему — номер
    и просьба подойти без ссылки на дело. Новая срочная карточка не завелась (сбой) — дело
    отвечает и по прежней: она ещё в очереди. Завелась — снятой карточки в ответе нет."""
    if not card_ids:
        return {}
    can_read = reads_complaints(await load_complaints_config(), by)
    asked = set(card_ids)
    refs: dict[uuid.UUID, ComplaintCardRef] = {}
    async with session_scope() as session:
        rows = await session.scalars(
            select(Complaint).where(
                or_(Complaint.card_request_id.in_(asked), Complaint.replaced_card_id.in_(asked))
            )
        )
        for row in rows:
            ref = ComplaintCardRef(
                number=row.number,
                wants_person=row.wants_person,
                complaint_id=row.id if can_read else None,
            )
            for card_id in (row.card_request_id, row.replaced_card_id):
                if card_id is not None and card_id in asked:
                    refs[card_id] = ref
    return refs


async def count_complaints(*, start: datetime, end: datetime) -> ComplaintDayCount:
    """Счёт за `[start, end)` для сводки дня; окно считает вызывающая сторона."""
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Complaint.card_request_id, Complaint.closed_at).where(
                    Complaint.created_at >= start, Complaint.created_at < end
                )
            )
        ).all()
    cancelled = await cancelled_cards([row.card_request_id for row in rows if row.closed_at])
    return ComplaintDayCount(
        opened=len(rows) - len(cancelled), open_now=await count_open_complaints()
    )


async def cancelled_cards(card_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """Карточки отменённых дел: дубль и ошибка в счёт жалоб не идут."""
    return {
        card.id
        for card in await requests_api.list_requests_by_ids(card_ids)
        if card.status is requests_api.RequestStatus.CANCELLED
    }


async def count_open_complaints() -> int:
    """Сколько дел не закрыто — сводке дня и команде включения (`tools/complaints.py`)."""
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
        links = await _links_of(session, [row])
    return (await _to_read([row], links))[0]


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


@dataclass(frozen=True)
class _Links:
    """Заявки и фото при делах, старые первыми."""

    requests: defaultdict[uuid.UUID, list[uuid.UUID]]
    photos: defaultdict[uuid.UUID, list[uuid.UUID]]


async def _links_of(session: AsyncSession, rows: Sequence[Complaint]) -> _Links:
    links = _Links(defaultdict(list), defaultdict(list))
    ids = [row.id for row in rows]
    if not ids:
        return links
    for link in await session.scalars(
        select(ComplaintRequest)
        .where(ComplaintRequest.complaint_id.in_(ids))
        .order_by(ComplaintRequest.created_at, ComplaintRequest.id)
    ):
        links.requests[link.complaint_id].append(link.request_id)
    for photo in await session.scalars(
        select(ComplaintPhoto)
        .where(ComplaintPhoto.complaint_id.in_(ids))
        .order_by(ComplaintPhoto.created_at, ComplaintPhoto.id)
    ):
        links.photos[photo.complaint_id].append(photo.file_id)
    return links


async def _to_read(rows: Sequence[Complaint], links: _Links) -> list[ComplaintRead]:
    """Вне сессии: карточки `requests` читает своей, и второе соединение разом не нужно."""
    if not rows:
        return []
    cards = {
        card.id: card
        for card in await requests_api.list_requests_by_ids([row.card_request_id for row in rows])
    }
    result = []
    for row in rows:
        card = cards.get(row.card_request_id)
        result.append(
            ComplaintRead(
                **{name: getattr(row, name) for name in _READ_FROM_ROW},
                state=state_of(row, card),
                taken_by=card.claimed_by_display_name if card is not None else None,
                closed_by=card.closed_by_display_name if card is not None else None,
                request_ids=tuple(links.requests[row.id]),
                photo_file_ids=tuple(links.photos[row.id]),
            )
        )
    return result
