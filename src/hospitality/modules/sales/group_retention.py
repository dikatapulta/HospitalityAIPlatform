"""Сроки и стирание данных группы (spec 0108 §5): строки списка гостей и текст листа.

- **Строки списка гостей** — данные гостя: тот же срок, что у данных о проживании
  (`messages_retention_days`, spec 0032 §6), от выезда группы; у отказа — от дня отмены
  (`closed_at`). Переданная в бронирование группа приезжает — срок от выезда; закрытая без дат —
  от закрытия. Строки удаляются; у версии остаются номер, число гостей и номеров.
- **Текст листа** — ранний заезд, поздний выезд, питание, пожелания — пишет менеджер, бывает
  о людях: уходит с лентой запроса (`scrub.scrub_inquiries`).
- **«Стереть данные человека»** — строки, где человек — гость (фамилия и имя целиком), и
  упоминание его соседом в других строках: имя — пометкой, сосед и примечание — NULL.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime, timedelta, tzinfo
from typing import Final

from pydantic import BaseModel
from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.group_models import SalesRoomingRow, SalesRoomingVersion, SalesSheet
from hospitality.modules.sales.models import InquiryStatus, SalesInquiry
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope

SCRUBBED_GUEST: Final = "Гость (обезличен)"


class FoundGuestRow(BaseModel):
    """Строка списка гостей, найденная по имени, — суперадмин сверяет, тот ли человек."""

    id: uuid.UUID
    inquiry_number: int
    version: int
    full_name: str


def _cancelled() -> ColumnElement[bool]:
    """Отказ — группа не приедет. Переданная в бронирование приедет: срок — от выезда."""
    return SalesInquiry.status == InquiryStatus.LOST


async def enforce_rooming_retention(now: datetime, zone: tzinfo) -> int:
    """Удалить строки списков групп, выехавших (или отменённых) дольше срока назад; число
    удалённых. Дата выезда — день отеля, и граница срока — тоже (§9, #1761)."""
    days = get_settings().messages_retention_days
    cutoff = now - timedelta(days=days)
    due = (
        select(SalesRoomingVersion.id)
        .join(SalesInquiry, SalesInquiry.id == SalesRoomingVersion.inquiry_id)
        .where(
            or_(
                _cancelled() & (SalesInquiry.closed_at < cutoff),
                ~_cancelled() & (SalesInquiry.check_out < cutoff.astimezone(zone).date()),
                # Без даты выезда — от закрытия: иначе строки закрытой группы жили бы вечно.
                ~_cancelled()
                & SalesInquiry.check_out.is_(None)
                & (SalesInquiry.closed_at < cutoff),
            )
        )
    )
    async with session_scope() as session:
        result = await session.execute(
            delete(SalesRoomingRow).where(SalesRoomingRow.version_id.in_(due))
        )
    return int(getattr(result, "rowcount", 0) or 0)


async def scrub_sheet_texts(session: AsyncSession, inquiry_ids: Collection[uuid.UUID]) -> None:
    """Текст листов запроса — с его лентой."""
    await session.execute(
        update(SalesSheet)
        .where(
            SalesSheet.inquiry_id.in_(list(inquiry_ids)),
            or_(
                SalesSheet.early_check_in.is_not(None),
                SalesSheet.late_check_out.is_not(None),
                SalesSheet.meals.is_not(None),
                SalesSheet.wishes.is_not(None),
            ),
        )
        .values(early_check_in=None, late_check_out=None, meals=None, wishes=None)
    )


def _full_name(first_last: bool) -> ColumnElement[str]:
    first = func.coalesce(SalesRoomingRow.first_name, "")
    parts = (first, SalesRoomingRow.last_name) if first_last else (SalesRoomingRow.last_name, first)
    joined = func.concat_ws(" ", *parts)
    return func.lower(func.regexp_replace(func.btrim(joined), r"\s+", " ", "g"))


def _name_filter(name: str) -> ColumnElement[bool]:
    return (SalesRoomingRow.last_name != SCRUBBED_GUEST) & or_(
        _full_name(first_last=False) == name, _full_name(first_last=True) == name
    )


async def find_guest_rows(session: AsyncSession, name: str) -> list[FoundGuestRow]:
    """Строки, где гость — этот человек: фамилия и имя целиком, в любом порядке."""
    if not name:
        return []
    rows = await session.execute(
        select(
            SalesRoomingRow.id,
            SalesInquiry.number,
            SalesRoomingVersion.version,
            SalesRoomingRow.last_name,
            SalesRoomingRow.first_name,
        )
        .join(SalesRoomingVersion, SalesRoomingVersion.id == SalesRoomingRow.version_id)
        .join(SalesInquiry, SalesInquiry.id == SalesRoomingVersion.inquiry_id)
        .where(_name_filter(name))
        .order_by(SalesInquiry.number, SalesRoomingVersion.version, SalesRoomingRow.line)
    )
    return [
        FoundGuestRow(
            id=row.id,
            inquiry_number=row.number,
            version=row.version,
            full_name=" ".join(filter(None, (row.last_name, row.first_name))),
        )
        for row in rows
    ]


def _name_orders(name: str) -> set[str]:
    """Имя целиком в порядках, какими его пишут соседом: «фамилия имя [отчество]» и «имя
    [отчество] фамилия»; «ё» — как «е», как сверяет соседей разбор списка."""
    words = name.replace("ё", "е").split()
    if not words:
        return set()
    return {" ".join(words), " ".join(words[1:] + words[:1]), " ".join(words[-1:] + words[:-1])}


async def scrub_guest_rows(session: AsyncSession, row_ids: Collection[uuid.UUID], name: str) -> int:
    """Обезличить найденные строки и упоминание человека соседом — и там, где своей строки у
    него нет; число строк-гостей."""
    count = 0
    if row_ids:
        result = await session.execute(
            update(SalesRoomingRow)
            .where(SalesRoomingRow.id.in_(list(row_ids)))
            .values(last_name=SCRUBBED_GUEST, first_name=None, roommate=None, note=None)
        )
        count = int(getattr(result, "rowcount", 0) or 0)
    if orders := _name_orders(name):
        spaced = func.regexp_replace(func.btrim(SalesRoomingRow.roommate), r"\s+", " ", "g")
        mate = func.replace(func.lower(spaced), "ё", "е")
        await session.execute(
            update(SalesRoomingRow).where(mate.in_(sorted(orders))).values(roommate=None)
        )
    return count
