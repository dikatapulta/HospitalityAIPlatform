"""Хвосты в замороженной редакции кассы (spec 0103 §4–§5, «Передача»).

«Зафиксировать» снимает открытые хвосты и закрытые с начала смены передачи — с исходом: id,
номер, вид, сумма, валюта и хэш текста; самого текста в редакции нет. Строки снимка входят
в хэш редакции (`reading.content_digest`) только когда они есть: хэш редакций без хвостов,
в том числе всех прежних, считается как раньше. Исправление закрытой передачи переносит
снимок исправляемой редакции: та смена уже прошла, хвосты сегодняшние ей не принадлежат.

Вставка — до заморозки редакции: после неё строки не примет триггер миграции 0140.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, time
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.shift_handover.access import Desk
from hospitality.modules.shift_handover.models import HandoverRevision, ShiftHandover
from hospitality.modules.shift_handover.tail_models import (
    HandoverTailLine,
    ShiftTail,
    TailKind,
    TailOutcome,
)
from hospitality.modules.shift_handover.tail_store import money_text, text_of

TailDigest = list[str | None]


@dataclass(frozen=True)
class _Row:
    tail_id: uuid.UUID
    rooms: str
    kind: TailKind
    amount: Decimal | None
    currency: str | None
    outcome: TailOutcome | None
    text_sha256: str | None

    def digest(self) -> TailDigest:
        return [
            str(self.tail_id),
            self.rooms,
            self.kind.value,
            money_text(self.amount, self.currency),
            self.outcome.value if self.outcome is not None else None,
            self.text_sha256,
        ]


def _start(desk: Desk, handover: ShiftHandover) -> datetime:
    shift = next((item for item in desk.config.shifts if item.key == handover.shift_key), None)
    if shift is None:
        return handover.created_at
    return datetime.combine(handover.shift_date, time.fromisoformat(shift.starts_at), desk.tzinfo)


async def _fresh(session: AsyncSession, desk: Desk, handover: ShiftHandover) -> list[_Row]:
    since = _start(desk, handover)
    tails = await session.scalars(
        select(ShiftTail).where(or_(ShiftTail.outcome.is_(None), ShiftTail.closed_at >= since))
    )
    rows = []
    for tail in tails:
        text = text_of(tail)
        digest = hashlib.sha256(text.encode()).hexdigest() if text else None
        rows.append(
            _Row(tail.id, tail.rooms, tail.kind, tail.amount, tail.currency, tail.outcome, digest)
        )
    return rows


async def _carried(session: AsyncSession, revision: HandoverRevision) -> list[_Row]:
    previous = await session.scalar(
        select(HandoverRevision.id)
        .where(
            HandoverRevision.handover_id == revision.handover_id,
            HandoverRevision.number < revision.number,
            HandoverRevision.frozen_at.is_not(None),
        )
        .order_by(HandoverRevision.number.desc())
        .limit(1)
    )
    if previous is None:
        return []
    lines = await session.scalars(
        select(HandoverTailLine).where(HandoverTailLine.revision_id == previous)
    )
    return [
        _Row(
            line.tail_id,
            line.rooms,
            line.kind,
            line.amount,
            line.currency,
            line.outcome,
            line.text_sha256,
        )
        for line in lines
    ]


async def snapshot_tails(
    session: AsyncSession, desk: Desk, handover: ShiftHandover, revision: HandoverRevision
) -> list[TailDigest]:
    """Записать хвосты редакции и вернуть их строки для хэша, по id хвоста."""
    if revision.after_close:
        rows = await _carried(session, revision)
    else:
        rows = await _fresh(session, desk, handover)
    if rows:
        await session.execute(
            insert(HandoverTailLine).values(
                [
                    {
                        "id": uuid.uuid4(),
                        "tenant_id": revision.tenant_id,
                        "revision_id": revision.id,
                        **asdict(row),
                    }
                    for row in rows
                ]
            )
        )
    return sorted(row.digest() for row in rows)
