"""Фото при деле о жалобе: приложить, узнать приложенные (spec 0119 §4, §5).

Фото лежит при деле, а не при заявке: фото заявки видит каждый, кто видит её карточку. Права
здесь нет — это чтение и запись кода платформы: содержимое файла отдаёт только
`complaint_read.read_complaint_photo`.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.feedback.complaint_card import lock_complaint
from hospitality.modules.feedback.complaint_schemas import MAX_COMPLAINT_PHOTOS, ComplaintForPhoto
from hospitality.modules.feedback.models import Complaint, ComplaintPhoto, ComplaintRequest
from hospitality.modules.feedback.slots import feedback_slot
from hospitality.platform.files import FilePurpose, UploadedFile
from hospitality.shared.db import session_scope


async def add_photos_in(
    session: AsyncSession, complaint_id: uuid.UUID, file_ids: Sequence[uuid.UUID]
) -> int:
    """Фото — до трёх на дело; вернуть, сколько приложено. Не фото заявки этого отеля —
    пропуск: внешний ключ проверяется в обход RLS, и чужой `file_id` лёг бы в связь (довод
    `requests.attach_request_photos`)."""
    if not file_ids:
        return 0
    attached = set(
        await session.scalars(
            select(ComplaintPhoto.file_id).where(ComplaintPhoto.complaint_id == complaint_id)
        )
    )
    own = set(
        await session.scalars(
            select(UploadedFile.id).where(
                UploadedFile.id.in_(file_ids),
                UploadedFile.purpose == FilePurpose.REQUEST_PHOTO.value,
            )
        )
    )
    fresh = [fid for fid in dict.fromkeys(file_ids) if fid in own and fid not in attached]
    room = max(MAX_COMPLAINT_PHOTOS - len(attached), 0)
    session.add_all(
        ComplaintPhoto(complaint_id=complaint_id, file_id=file_id) for file_id in fresh[:room]
    )
    return len(fresh[:room])


@feedback_slot()
async def add_complaint_photos(complaint_id: uuid.UUID, file_ids: Sequence[uuid.UUID]) -> int:
    """Приложить фото гостя к делу; вернуть, сколько приложено. Повтор и четвёртое — пропуск."""
    async with session_scope() as session:
        await lock_complaint(session, complaint_id)
        return await add_photos_in(session, complaint_id, file_ids)


async def complaint_for_photo(
    conversation_id: uuid.UUID, *, since: datetime
) -> ComplaintForPhoto | None:
    """Открытое дело диалога, о котором может быть фото; не трогали с `since` — None: фото спустя
    день уже не о ней. К делу или к заявке — решает канал, он знает, о чём гость писал последним."""
    async with session_scope() as session:
        row = (
            await session.scalars(
                select(Complaint)
                .where(
                    Complaint.conversation_id == conversation_id,
                    Complaint.closed_at.is_(None),
                    Complaint.updated_at >= since,
                )
                .order_by(Complaint.number.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        linked = await session.scalars(
            select(ComplaintRequest.request_id).where(ComplaintRequest.complaint_id == row.id)
        )
        return ComplaintForPhoto(
            complaint_id=row.id,
            number=row.number,
            touched_at=row.updated_at,
            request_ids=tuple(linked),
        )


async def complaint_photo_ids(file_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Какие из файлов уже лежат при делах: в заявку, не связанную с делом, они не идут."""
    if not file_ids:
        return set()
    async with session_scope() as session:
        return set(
            await session.scalars(
                select(ComplaintPhoto.file_id).where(ComplaintPhoto.file_id.in_(file_ids))
            )
        )
