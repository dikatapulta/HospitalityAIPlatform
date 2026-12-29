"""Общие шаги хвостов: разбор вписанного, шифртекст сути, замок хвоста, история, чтение.

Суть хвоста и тексты истории — шифртекст канона `platform/field_encryption.py` (AAD строки).
Номер карты в сути и примечании вырезает `shared/pii.mask_payment_card_numbers` до записи;
подсказка «без имени и телефона» — на экране (spec 0103 §5, «Текст»). Замок — строка хвоста
(`SELECT … FOR UPDATE`): правка, закрытие и открытие заново одного хвоста идут по очереди.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.shift_handover.access import Desk
from hospitality.modules.shift_handover.blank import parse_sum
from hospitality.modules.shift_handover.errors import bad_value, not_found
from hospitality.modules.shift_handover.tail_models import (
    MAX_EVENT_VALUE_CHARS,
    MAX_ROOMS_CHARS,
    ShiftTail,
    ShiftTailEvent,
    TailEventKind,
    TailKind,
    TailOutcome,
)
from hospitality.modules.shift_handover.tail_schemas import TailEventRead, TailRead
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.shared.db import utc_now
from hospitality.shared.metrics import set_shift_tails_open
from hospitality.shared.pii import mask_payment_card_numbers

_TEXT: Final = "text_ciphertext"
_PROOF: Final = "proof_ciphertext"
# Один номер без разделителей — с ним хвост связывается с проживанием (§5, «Выезд»).
_SINGLE_ROOM: Final = re.compile(r"[^\s,;/]{1,20}")


def clean_rooms(text: str) -> str:
    value = " ".join(text.split())
    if not value or len(value) > MAX_ROOMS_CHARS:
        raise bad_value("rooms")
    return value


def single_room(rooms: str) -> str | None:
    return rooms if _SINGLE_ROOM.fullmatch(rooms) else None


def clean_text(text: str, limit: int, *, required: bool) -> str:
    """Текст одной строкой, номер карты вырезан; пусто при `required` или длиннее предела —
    ERR-HANDOVER-004 (`text_required` | `text`)."""
    value = " ".join(text.split())
    if required and not value:
        raise bad_value("text_required")
    if len(value) > limit:
        raise bad_value("text")
    return mask_payment_card_numbers(value)


def parse_amount(text: str) -> Decimal | None:
    """«50 000», «100+37» → сумма; пусто — без суммы; ноль — ERR-HANDOVER-004 (`amount`)."""
    value = parse_sum(text, whole=False)
    if value is not None and value == 0:
        raise bad_value("amount")
    return value


def checked_currency(desk: Desk, kind: TailKind, amount: Decimal | None, text: str) -> str | None:
    """Валюта суммы (§5): «Депозит» и прочие — в валюте отеля, «Ценности на хранении» — ещё
    в валюте из `tail_currencies`; без суммы валюты нет. Чужая — ERR-HANDOVER-004."""
    if amount is None:
        return None
    code = text.strip().upper() or desk.config.currency
    allowed = {desk.config.currency}
    if kind is TailKind.VALUABLES:
        allowed.update(desk.config.tail_currencies)
    if code not in allowed:
        raise bad_value("currency")
    return code


def money_text(amount: Decimal | None, currency: str | None) -> str | None:
    """Сумма в истории — «50000.00 KZT»: сумма не текст о госте и не стирается."""
    return f"{amount:.2f} {currency}"[:MAX_EVENT_VALUE_CHARS] if amount is not None else None


def tail_aad(tail: ShiftTail) -> str:
    return field_aad(tail.tenant_id, ShiftTail.__tablename__, tail.id, _TEXT)


def event_aad(event: ShiftTailEvent, column: str) -> str:
    return field_aad(event.tenant_id, ShiftTailEvent.__tablename__, event.id, column)


def store_text(tail: ShiftTail, text: str) -> None:
    tail.text_ciphertext = encrypt_field(text, tail_aad(tail))


def text_of(tail: ShiftTail) -> str | None:
    blob = tail.text_ciphertext
    return decrypt_field(blob, tail_aad(tail)) if blob is not None else None


async def locked_tail(session: AsyncSession, tail_id: uuid.UUID) -> ShiftTail:
    tail = await session.scalar(
        select(ShiftTail)
        .where(ShiftTail.id == tail_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if tail is None:
        raise not_found()
    return tail


def add_event(
    session: AsyncSession,
    tail: ShiftTail,
    actor_user_id: uuid.UUID,
    event: TailEventKind,
    *,
    field: str | None = None,
    before: str | None = None,
    after: str | None = None,
    text: dict[str, str] | None = None,
    outcome: TailOutcome | None = None,
    proof_json: str | None = None,
) -> None:
    row = ShiftTailEvent(
        id=uuid.uuid4(),
        tenant_id=tail.tenant_id,
        tail_id=tail.id,
        event=event,
        field=field,
        value_before=before,
        value_after=after,
        outcome=outcome,
        actor_user_id=actor_user_id,
        created_at=utc_now(),
    )
    if text is not None:
        row.text_ciphertext = encrypt_field(
            json.dumps(text, ensure_ascii=False), event_aad(row, _TEXT)
        )
    if proof_json is not None:
        row.proof_ciphertext = encrypt_field(proof_json, event_aad(row, _PROOF))
    session.add(row)


def _event_read(row: ShiftTailEvent) -> TailEventRead:
    before, after, note = row.value_before, row.value_after, None
    if row.text_ciphertext is not None:
        data: dict[str, Any] = json.loads(decrypt_field(row.text_ciphertext, event_aad(row, _TEXT)))
        note = data.get("note")
        before, after = data.get("before", before), data.get("after", after)
    return TailEventRead(
        event=row.event,
        field=row.field,
        before=before,
        after=after,
        text=note,
        outcome=row.outcome,
        confirmed=row.proof_ciphertext is not None,
        actor_user_id=row.actor_user_id,
        at=row.created_at,
    )


async def events_of(
    session: AsyncSession, tail_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[TailEventRead]]:
    found: defaultdict[uuid.UUID, list[TailEventRead]] = defaultdict(list)
    if tail_ids:
        rows = await session.scalars(
            select(ShiftTailEvent)
            .where(ShiftTailEvent.tail_id.in_(tail_ids))
            .order_by(ShiftTailEvent.created_at, ShiftTailEvent.id)
            .execution_options(populate_existing=True)
        )
        for row in rows:
            found[row.tail_id].append(_event_read(row))
    return found


def tail_read(tail: ShiftTail, events: Sequence[TailEventRead] = ()) -> TailRead:
    return TailRead(
        id=tail.id,
        rooms=tail.rooms,
        kind=tail.kind,
        amount=tail.amount,
        currency=tail.currency,
        had_amount=tail.had_amount,
        text=text_of(tail),
        outcome=tail.outcome,
        stay_linked=tail.stay_id is not None,
        guest_left_at=tail.guest_left_at,
        created_at=tail.created_at,
        created_by_user_id=tail.created_by_user_id,
        closed_at=tail.closed_at,
        closed_by_user_id=tail.closed_by_user_id,
        events=tuple(events),
    )


async def read_one(session: AsyncSession, tail: ShiftTail) -> TailRead:
    await session.flush()
    return tail_read(tail, (await events_of(session, [tail.id]))[tail.id])


async def refresh_open_gauge(session: AsyncSession) -> None:
    """`shift_tails_open` отеля — после каждого шага, меняющего число открытых (§9)."""
    await session.flush()
    count = await session.scalar(
        select(func.count()).select_from(ShiftTail).where(ShiftTail.outcome.is_(None))
    )
    set_shift_tails_open(int(count or 0))
