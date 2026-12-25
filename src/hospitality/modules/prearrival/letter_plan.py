"""Кому писать до заезда: расписание и правила «не пишем» (spec 0101 §6).

Письмо открывается накануне заезда в `send_hour` по поясу отеля; бронь, пришедшая позже, —
сразу. Тихие часы держит шаг (`letters.py`). Пишем живому приглашению, чьей брони ещё нет в
доме и которая есть в последнем отчёте. Не пишем: адреса нет (или почта ему не доставит —
не ASCII), адрес в отказах, один адрес на трёх и более бронях горизонта — это агент или
организатор, а не гость. Решение «не пишем» держится до следующего отчёта
(`message_source_id`): адрес, вписанный в Opera позже, письмо ещё получит, а почта не
расшифровывается каждую минуту. Отказ транспорта — до трёх повторов за два часа.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.prearrival.models import ArrivalInvite, InviteState, MessageState
from hospitality.modules.prearrival.optouts import address_hmac, opted_out
from hospitality.platform.config import TenantConfig
from hospitality.shared.ports.mailbox import normalize_address
from hospitality.shared.ports.pms import PmsArrivals

# Повторы после отказа — от первой попытки; позже двух часов повтора нет (§6).
RETRY_AFTER: Final = (timedelta(minutes=10), timedelta(minutes=40), timedelta(minutes=100))
RETRY_WINDOW: Final = timedelta(hours=2)
# Столько броней горизонта с одним адресом — уже не гость.
SHARED_ADDRESS_BOOKINGS: Final = 3

# Состояния, из которых письмо ещё может уйти.
PENDING: Final = (
    MessageState.NONE,
    MessageState.SKIPPED,
    MessageState.DRY_RUN,
    MessageState.FAILED,
)


@dataclass(frozen=True)
class PlannedLetter:
    """Письмо к отправке: адрес живёт только в памяти прохода."""

    invite_id: uuid.UUID
    arrival: date
    address: str
    address_hmac: str
    lang: str | None


@dataclass(frozen=True)
class LetterPlan:
    letters: tuple[PlannedLetter, ...]
    # Приглашение → причина «не пишем»: no_address | opted_out | shared_address.
    skipped: dict[uuid.UUID, str]


def in_quiet_hours(moment: datetime, config: TenantConfig) -> bool:
    """Тихие часы [начало, конец) по поясу отеля; начало позже конца — через полночь."""
    hour = moment.astimezone(config.tzinfo).hour
    start, end = config.prearrival.quiet_hours
    return start <= hour < end if start < end else hour >= start or hour < end


async def due_invites(
    session: AsyncSession, config: TenantConfig, *, source_id: uuid.UUID, now: datetime
) -> list[ArrivalInvite]:
    """Приглашения, по которым письму пора: час пришёл и письма по брони ещё не было."""
    rows = await session.scalars(
        select(ArrivalInvite)
        .where(
            ArrivalInvite.state == InviteState.EXPECTED,
            ArrivalInvite.stay_seen_at.is_(None),
            ArrivalInvite.missed_snapshots == 0,
            ArrivalInvite.arrival_date >= now.astimezone(config.tzinfo).date(),
            ArrivalInvite.message_state.in_(PENDING),
        )
        .order_by(ArrivalInvite.arrival_date, ArrivalInvite.created_at, ArrivalInvite.id)
    )
    return [
        invite
        for invite in rows
        if now >= _opens_at(invite.arrival_date, config)
        and _still_wanted(invite, config, source_id=source_id, now=now)
    ]


def _opens_at(arrival: date, config: TenantConfig) -> datetime:
    return datetime.combine(
        arrival - timedelta(days=1), time(config.prearrival.send_hour), tzinfo=config.tzinfo
    )


def _still_wanted(
    invite: ArrivalInvite, config: TenantConfig, *, source_id: uuid.UUID, now: datetime
) -> bool:
    match invite.message_state:
        case MessageState.SKIPPED:
            return invite.message_source_id != source_id
        case MessageState.DRY_RUN:
            return config.prearrival.messages == "auto"
        case MessageState.FAILED:
            return _retry_due(invite, now)
        case _:
            return True


def _retry_due(invite: ArrivalInvite, now: datetime) -> bool:
    first = invite.message_first_attempt_at
    if first is None or not 1 <= invite.message_attempts <= len(RETRY_AFTER):
        return False
    return first + RETRY_AFTER[invite.message_attempts - 1] <= now <= first + RETRY_WINDOW


async def plan_letters(
    session: AsyncSession,
    config: TenantConfig,
    due: list[ArrivalInvite],
    contacts: PmsArrivals,
    *,
    now: datetime,
) -> LetterPlan:
    """Развести приглашения на письма и «не пишем» по адресам последнего отчёта."""
    today = now.astimezone(config.tzinfo).date()
    horizon_end = today + timedelta(days=config.prearrival.days_ahead)
    rows = {
        row.booking_ref: (address, row.lang)
        for row in contacts.rows
        if (address := _address(row.email)) is not None
    }
    bookings_of = Counter(
        rows[row.booking_ref][0]
        for row in contacts.rows
        if row.booking_ref in rows and today <= row.arrival <= horizon_end
    )
    hmacs = {
        invite.id: address_hmac(rows[invite.booking_ref][0])
        for invite in due
        if invite.booking_ref in rows
    }
    refused = await opted_out(session, set(hmacs.values()))
    letters: list[PlannedLetter] = []
    skipped: dict[uuid.UUID, str] = {}
    for invite in due:
        if invite.id not in hmacs:
            skipped[invite.id] = "no_address"
            continue
        address, lang = rows[invite.booking_ref]
        if hmacs[invite.id] in refused:
            skipped[invite.id] = "opted_out"
        elif bookings_of[address] >= SHARED_ADDRESS_BOOKINGS:
            skipped[invite.id] = "shared_address"
        else:
            letters.append(
                PlannedLetter(invite.id, invite.arrival_date, address, hmacs[invite.id], lang)
            )
    return LetterPlan(tuple(letters), skipped)


def _address(email: str | None) -> str | None:
    if email is None or not email.isascii():
        return None
    try:
        return normalize_address(email)
    except ValueError:
        return None
