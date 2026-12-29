"""Мероприятие банкета и его записки в базе (spec 0117 §6–§7, #1897): шифртекст названия, выборки
записок одного мероприятия. Прав здесь нет — их проверяет вызывающий.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import tzinfo
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Subquery

from hospitality.modules.memos.banquet_models import (
    MemoBanquet,
    MemoBanquetChange,
    MemoBanquetMemo,
)
from hospitality.modules.memos.banquet_schemas import BanquetEvent, BanquetRead
from hospitality.modules.memos.codec import open_row, seal_row
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo, MemoStatus

# Место записки свободно: возвращённую и отозванную заменяет новая; остальные его занимают.
FREED_STATUSES: Final = (MemoStatus.RETURNED, MemoStatus.WITHDRAWN)


def seal_banquet_title(banquet: MemoBanquet, title: str) -> bytes:
    return seal_row(
        banquet.tenant_id, MemoBanquet.__tablename__, banquet.id, "title_ciphertext", title
    )


def banquet_event(banquet: MemoBanquet, zone: tzinfo) -> BanquetEvent:
    """Мероприятие словами записки: день и время — по поясу отеля."""
    local = banquet.starts_at.astimezone(zone)
    title = open_row(
        banquet.tenant_id,
        MemoBanquet.__tablename__,
        banquet.id,
        "title_ciphertext",
        banquet.title_ciphertext,
    )
    return BanquetEvent(
        title=title,
        day=local.date(),
        start=f"{local:%H:%M}",
        hall=banquet.hall,
        guests=banquet.guests,
    )


def snapshot_read(form: MemoForm | None) -> BanquetRead | None:
    """Банкет отправленной записки — из её снимка: карточка, печать и архив показывают подписанное,
    а не нынешнее. Черновика и небанкетной записки здесь нет — None."""
    if form is None or form.banquet is None:
        return None
    record = form.banquet
    return BanquetRead(
        event=record.event,
        supply_method=form.method,
        amount=record.amount,
        amount_base=record.calc.supply.base if record.calc.supply is not None else None,
        standard=record.standard,
        calc=record.calc,
    )


async def linked_banquet(
    session: AsyncSession, memo_id: uuid.UUID, *, lock: bool = False
) -> MemoBanquet | None:
    """Мероприятие записки; `lock` — до конца транзакции: замену записки на месте заводят по
    одной (`place_holder`)."""
    query = (
        select(MemoBanquet)
        .join(MemoBanquetMemo, MemoBanquetMemo.banquet_id == MemoBanquet.id)
        .where(MemoBanquetMemo.memo_id == memo_id)
    )
    if lock:
        query = query.with_for_update(of=MemoBanquet)
    found: MemoBanquet | None = await session.scalar(query)
    return found


async def banquet_link(session: AsyncSession, memo_id: uuid.UUID) -> MemoBanquetMemo | None:
    found: MemoBanquetMemo | None = await session.scalar(
        select(MemoBanquetMemo).where(MemoBanquetMemo.memo_id == memo_id)
    )
    return found


async def closing_change(
    session: AsyncSession, banquet_id: uuid.UUID, version: int
) -> MemoBanquetChange | None:
    """Чем закрыта эта версия мероприятия: его изменили или отменили; действует — None."""
    found: MemoBanquetChange | None = await session.scalar(
        select(MemoBanquetChange).where(
            MemoBanquetChange.banquet_id == banquet_id, MemoBanquetChange.version == version
        )
    )
    return found


async def is_closed(session: AsyncSession, memo_id: uuid.UUID) -> bool:
    """Закрыта ли версия мероприятия, к которой относится записка: новой на её месте не завести.
    Вызывающий держит мероприятие (`linked_banquet`, `lock`)."""
    link = await banquet_link(session, memo_id)
    return link is not None and (
        await closing_change(session, link.banquet_id, link.version) is not None
    )


def _own_link(memo_id: uuid.UUID) -> Subquery:
    return select(MemoBanquetMemo).where(MemoBanquetMemo.memo_id == memo_id).subquery()


async def version_memos(
    session: AsyncSession, banquet_id: uuid.UUID, version: int, *, lock: bool = False
) -> dict[int, Memo]:
    """Нынешние записки версии мероприятия по местам: занявшая место, а нет такой — последняя из
    заведённых. С `lock` — под блокировкой всех записок версии, по порядку id: действие, начатое
    раньше, закончится до ответа (вызывающий уже держит мероприятие)."""
    links = {
        link.memo_id: link
        for link in await session.scalars(
            select(MemoBanquetMemo).where(
                MemoBanquetMemo.banquet_id == banquet_id, MemoBanquetMemo.version == version
            )
        )
    }
    query = select(Memo).where(Memo.id.in_(links)).order_by(Memo.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    memos = list(await session.scalars(query))
    memos.sort(key=lambda memo: (links[memo.id].place, links[memo.id].created_at))
    return current_places((links[memo.id].place, memo) for memo in memos)


def current_places(rows: Iterable[tuple[int, Memo]]) -> dict[int, Memo]:
    """Одна записка на место из заведённых по порядку: занявшая его, а нет такой — последняя."""
    current: dict[int, Memo] = {}
    for place, memo in rows:
        if place not in current or current[place].status in FREED_STATUSES:
            current[place] = memo
    return current


async def place_memos(session: AsyncSession, memo_id: uuid.UUID) -> list[tuple[int, Memo]]:
    """Нынешние записки того же мероприятия и той же его версии — `version_memos`."""
    link = await banquet_link(session, memo_id)
    if link is None:
        return []
    return sorted((await version_memos(session, link.banquet_id, link.version)).items())


async def place_holder(session: AsyncSession, memo_id: uuid.UUID) -> Memo | None:
    """Записка, занявшая место этой; место свободно — None. Второй живой записки на месте не бывает:
    по двум выплатили бы дважды. Вызывающий держит мероприятие (`linked_banquet`, `lock`)."""
    own = _own_link(memo_id)
    holder: Memo | None = await session.scalar(
        select(Memo)
        .join(MemoBanquetMemo, MemoBanquetMemo.memo_id == Memo.id)
        .where(
            MemoBanquetMemo.banquet_id == own.c.banquet_id,
            MemoBanquetMemo.version == own.c.version,
            MemoBanquetMemo.place == own.c.place,
            Memo.status.not_in(FREED_STATUSES),
        )
        .limit(1)
    )
    return holder


async def put_on_place(session: AsyncSession, source_id: uuid.UUID, memo: Memo) -> None:
    """Новая записка — на место той, взамен которой она."""
    link = await banquet_link(session, source_id)
    assert link is not None  # `is_banquet`: связь уходит только вместе с запиской
    session.add(
        MemoBanquetMemo(
            tenant_id=memo.tenant_id,
            banquet_id=link.banquet_id,
            version=link.version,
            place=link.place,
            memo_id=memo.id,
        )
    )


def replaces(source: Memo) -> uuid.UUID | None:
    """Взамен какой записки новая на том же месте: самой `source`, а она не отправлялась — той,
    которую заменяла она. Неотправленная уйдёт по сроку раньше, и ссылка пропала бы из подписанного
    новой."""
    return source.id if source.sent_at is not None else source.based_on_id


async def rejected_numbers(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """«По банкету отказ: СЗ-…» — номера отказанных записок того же мероприятия по id записки."""
    ids = list(memo_ids)
    found: defaultdict[uuid.UUID, list[str]] = defaultdict(list)
    if not ids:
        return found
    own = (
        select(MemoBanquetMemo.memo_id, MemoBanquetMemo.banquet_id, MemoBanquetMemo.version)
        .where(MemoBanquetMemo.memo_id.in_(ids))
        .subquery()
    )
    rows = await session.execute(
        select(own.c.memo_id, Memo.number)
        .join(
            MemoBanquetMemo,
            (MemoBanquetMemo.banquet_id == own.c.banquet_id)
            & (MemoBanquetMemo.version == own.c.version),
        )
        .join(Memo, Memo.id == MemoBanquetMemo.memo_id)
        .where(Memo.status == MemoStatus.REJECTED)
        .order_by(MemoBanquetMemo.place, MemoBanquetMemo.created_at)
    )
    for memo_id, number in rows:
        found[memo_id].append(number or "")
    return found
