"""Хвосты передачи смены: запись, правка, примечание, открытие заново, лист (spec 0103 §5).

Хвост — открытая позиция номера, а не строка смены: живёт от записи до закрытия и по сменам
не копируется. Вести хвосты — служба ресепшена любого уровня и менеджер (§9, `access.py`).
Каждый шаг дописывает историю (`shift_tail_events`): «было → стало» поля, примечание, открыт
заново. Закрытие с исходом и подтверждения — `tail_close.py`; выезд гостя — `tail_departure.py`.

У отеля с чтением Opera хвост одного номера связывается с заселённым в нём проживанием: так
выезд гостя ставит отметку хвосту, а следующий гость номера хвоста не наследует. В логах — id,
вид и исход; номера, суммы и текста нет.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, or_, select

from hospitality.modules.guests import api as guests_api
from hospitality.modules.shift_handover.access import Desk, load_desk, shift_at
from hospitality.modules.shift_handover.errors import bad_value, unknown_field, wrong_state
from hospitality.modules.shift_handover.tail_models import (
    MAX_TAIL_NOTE_CHARS,
    MAX_TAIL_TEXT_CHARS,
    ShiftTail,
    TailEventKind,
    TailKind,
)
from hospitality.modules.shift_handover.tail_schemas import (
    CurrencyTotal,
    TailBoard,
    TailChange,
    TailInput,
    TailNote,
    TailRead,
)
from hospitality.modules.shift_handover.tail_store import (
    add_event,
    checked_currency,
    clean_rooms,
    clean_text,
    events_of,
    locked_tail,
    money_text,
    parse_amount,
    read_one,
    refresh_open_gauge,
    single_room,
    store_text,
    tail_read,
    text_of,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

TAIL_FIELDS: Final = ("rooms", "kind", "amount", "currency", "text")


async def _stay_for(desk: Desk, rooms: str) -> uuid.UUID | None:
    """Заселённое проживание номера — у отеля с чтением Opera и только у хвоста одного номера."""
    room = single_room(rooms)
    if not desk.reads_opera or room is None:
        return None
    stay = await guests_api.find_active_stay(room)
    return stay.id if stay is not None else None


async def open_tail(staff: StaffContext, data: TailInput) -> TailRead:
    """Записать хвост; номер, вид и суть обязательны, сумма и валюта — по правилам §5."""
    desk = await load_desk(staff)
    rooms = clean_rooms(data.rooms)
    text = clean_text(data.text, MAX_TAIL_TEXT_CHARS, required=True)
    amount = parse_amount(data.amount)
    currency = checked_currency(desk, data.kind, amount, data.currency)
    stay_id = await _stay_for(desk, rooms)
    now = utc_now()
    async with session_scope() as session:
        tail = ShiftTail(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            rooms=rooms,
            stay_id=stay_id,
            kind=data.kind,
            amount=amount,
            currency=currency,
            had_amount=amount is not None,
            created_by_user_id=staff.user_id,
            created_at=now,
            updated_at=now,
        )
        store_text(tail, text)
        session.add(tail)
        add_event(
            session,
            tail,
            staff.user_id,
            TailEventKind.OPENED,
            after=money_text(amount, currency),
        )
        result = await read_one(session, tail)
        await refresh_open_gauge(session)
    logger.info(
        "shift_tail.opened",
        tail_id=str(result.id),
        kind=data.kind.value,
        stay_linked=stay_id is not None,
        actor_user_id=str(staff.user_id),
    )
    return result


async def change_tail(staff: StaffContext, tail_id: uuid.UUID, change: TailChange) -> TailRead:
    """Поле открытого хвоста; закрытый — ERR-HANDOVER-002, поля нет — ERR-HANDOVER-003.
    История пишет «было → стало»; сумма и валюта проверяются вместе с видом (§5)."""
    desk = await load_desk(staff)
    if change.name not in TAIL_FIELDS:
        raise unknown_field(change.name)
    stay_id: uuid.UUID | None = None
    if change.name == "rooms":
        stay_id = await _stay_for(desk, clean_rooms(change.value))
    async with session_scope() as session:
        tail = await locked_tail(session, tail_id)
        if tail.outcome is not None:
            raise wrong_state()
        before_money = money_text(tail.amount, tail.currency)
        if change.name == "text":
            before_text = text_of(tail) or ""
            after_text = clean_text(change.value, MAX_TAIL_TEXT_CHARS, required=True)
            if after_text == before_text:
                return await read_one(session, tail)
            store_text(tail, after_text)
            tail.text_erased_at = None
            text = {"before": before_text, "after": after_text}
            add_event(session, tail, staff.user_id, TailEventKind.CHANGED, field="text", text=text)
        else:
            before, after = _apply(desk, tail, change, stay_id)
            if before == after:
                return await read_one(session, tail)
            add_event(
                session,
                tail,
                staff.user_id,
                TailEventKind.CHANGED,
                field=change.name,
                before=before,
                after=after,
            )
        tail.updated_at = utc_now()
        result = await read_one(session, tail)
    logger.info(
        "shift_tail.changed",
        tail_id=str(tail_id),
        field=change.name,
        amount_changed=money_text(tail.amount, tail.currency) != before_money,
        actor_user_id=str(staff.user_id),
    )
    return result


def _apply(
    desk: Desk, tail: ShiftTail, change: TailChange, stay_id: uuid.UUID | None
) -> tuple[str | None, str | None]:
    """Поле номера, вида, суммы или валюты; «было» и «стало» — для истории."""
    if change.name == "rooms":
        before = tail.rooms
        tail.rooms = clean_rooms(change.value)
        if tail.guest_left_at is None:
            tail.stay_id = stay_id
        return before, tail.rooms
    if change.name == "kind":
        try:
            kind = TailKind(change.value)
        except ValueError:
            raise bad_value("tail_kind") from None
        before_kind = tail.kind.value
        tail.currency = checked_currency(desk, kind, tail.amount, tail.currency or "")
        tail.kind = kind
        return before_kind, kind.value
    before_money = money_text(tail.amount, tail.currency)
    amount = parse_amount(change.value) if change.name == "amount" else tail.amount
    currency_text = change.value if change.name == "currency" else (tail.currency or "")
    tail.currency = checked_currency(desk, tail.kind, amount, currency_text)
    tail.amount = amount
    tail.had_amount = tail.had_amount or amount is not None
    return before_money, money_text(tail.amount, tail.currency)


async def add_note(staff: StaffContext, tail_id: uuid.UUID, note: TailNote) -> TailRead:
    """Примечание к хвосту — и у закрытого: история дописывается всегда."""
    await load_desk(staff)
    text = clean_text(note.text, MAX_TAIL_NOTE_CHARS, required=True)
    async with session_scope() as session:
        tail = await locked_tail(session, tail_id)
        add_event(session, tail, staff.user_id, TailEventKind.NOTE, text={"note": text})
        tail.updated_at = utc_now()
        result = await read_one(session, tail)
    logger.info("shift_tail.noted", tail_id=str(tail_id), actor_user_id=str(staff.user_id))
    return result


async def reopen_tail(staff: StaffContext, tail_id: uuid.UUID) -> TailRead:
    """«Открыть заново» закрытый хвост; открытый — ERR-HANDOVER-002."""
    await load_desk(staff)
    async with session_scope() as session:
        tail = await locked_tail(session, tail_id)
        if tail.outcome is None:
            raise wrong_state()
        before = tail.outcome
        tail.outcome = None
        tail.closed_at = None
        tail.closed_by_user_id = None
        tail.updated_at = utc_now()
        add_event(session, tail, staff.user_id, TailEventKind.REOPENED, before=before.value)
        result = await read_one(session, tail)
        await refresh_open_gauge(session)
    logger.info(
        "shift_tail.reopened",
        tail_id=str(tail_id),
        outcome_before=before.value,
        actor_user_id=str(staff.user_id),
    )
    return result


def shift_start(desk: Desk, now: datetime) -> datetime:
    """Начало идущей смены отеля, UTC: от него — «закрыты за смену»."""
    local = now.astimezone(desk.tzinfo)
    shift_date, shift = shift_at(desk.config, local)
    return datetime.combine(shift_date, time.fromisoformat(shift.starts_at), desk.tzinfo)


def _sort_key(tail: TailRead) -> tuple[bool, str, datetime]:
    return (not tail.departed_open, tail.rooms.casefold().zfill(8), tail.created_at)


def totals(tails: Sequence[TailRead]) -> tuple[CurrencyTotal, ...]:
    """Итоги открытых по каждой валюте отдельно; по курсу ничего не пересчитывается (§5)."""
    sums: defaultdict[str, Decimal] = defaultdict(Decimal)
    for tail in tails:
        if tail.amount is not None and tail.currency is not None:
            sums[tail.currency] += tail.amount
    return tuple(CurrencyTotal(currency=code, amount=sums[code]) for code in sorted(sums))


async def tail_board(staff: StaffContext) -> TailBoard:
    """Лист хвостов: открытые — выехавшие гости первыми, затем по номеру; закрытые за смену."""
    desk = await load_desk(staff)
    since = shift_start(desk, utc_now())
    async with session_scope() as session:
        rows = list(
            await session.scalars(
                select(ShiftTail).where(
                    or_(ShiftTail.outcome.is_(None), ShiftTail.closed_at >= since)
                )
            )
        )
        events = await events_of(session, [row.id for row in rows])
    tails = [tail_read(row, events[row.id]) for row in rows]
    opened = sorted((tail for tail in tails if tail.outcome is None), key=_sort_key)
    closed = sorted(
        (tail for tail in tails if tail.outcome is not None),
        key=lambda tail: tail.closed_at or tail.created_at,
        reverse=True,
    )
    return TailBoard(
        open=tuple(opened),
        closed=tuple(closed),
        totals=totals(opened),
        currency=desk.config.currency,
        tail_currencies=desk.config.tail_currencies,
        reads_opera=desk.reads_opera,
        senior=desk.senior,
    )


async def count_departed_open() -> int:
    """«Гость выехал, хвост не закрыт» — число у пункта меню; права и флаг проверяет кабинет."""
    async with session_scope() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(ShiftTail)
            .where(ShiftTail.outcome.is_(None), ShiftTail.guest_left_at.is_not(None))
        )
    return int(count or 0)


async def stays_with_open_tails(stay_ids: Sequence[uuid.UUID]) -> frozenset[uuid.UUID]:
    """Проживания с открытым хвостом — метка «хвост» в карточке проживания (§5)."""
    if not stay_ids:
        return frozenset()
    async with session_scope() as session:
        found = await session.scalars(
            select(ShiftTail.stay_id)
            .where(ShiftTail.stay_id.in_(stay_ids), ShiftTail.outcome.is_(None))
            .distinct()
        )
        return frozenset(stay_id for stay_id in found if stay_id is not None)
