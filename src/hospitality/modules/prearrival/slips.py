"""Листки по брони для ресепшена: пачка на день, один листок, поиск брони (spec 0101 §5).

Печать листка — это выпуск бумажной ссылки заезда: токен виден один раз, на листке.
Ссылку из письма печать не трогает; повторный листок той же брони гасит прежний
бумажный (`links.issue_arrival_link`). Кто печатал, пишет в лог кабинет.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import date
from typing import Final

from sqlalchemy import ColumnElement, func, select

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival.links import (
    _links_config,
    hash_arrival_token,
    issue_arrival_link,
)
from hospitality.modules.prearrival.models import (
    ArrivalInvite,
    ArrivalLink,
    InviteState,
    LinkDelivery,
)
from hospitality.modules.prearrival.schemas import ArrivalInviteRead, ArrivalSlip
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Совпадений поиска по последним знакам на экране; больше — просят ввести больше знаков.
MAX_BOOKING_MATCHES: Final = 20


async def count_day_slips() -> int:
    """Сколько листков напечатает `issue_day_slips` сейчас."""
    today = await _hotel_today()
    async with session_scope() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(ArrivalInvite)
            .where(*_awaiting_on(today), ~_has_paper_link())
        )
    return count or 0


async def issue_day_slips() -> list[ArrivalSlip]:
    """Пачка на сегодня по поясу отеля: заезды без бумажной ссылки, по порядку номеров брони.

    Приглашения дня запираются первым запросом, бумажные ссылки ищутся вторым: две
    одновременные печати не выпускают одной брони по листку каждая.
    """
    today = await _hotel_today()
    slips: list[ArrivalSlip] = []
    async with session_scope() as session:
        locked = await session.scalars(
            select(ArrivalInvite.id)
            .where(*_awaiting_on(today))
            .order_by(ArrivalInvite.id)
            .with_for_update()
        )
        invites = await session.scalars(
            select(ArrivalInvite)
            .where(ArrivalInvite.id.in_(list(locked)), ~_has_paper_link())
            .order_by(ArrivalInvite.booking_ref)
        )
        for invite in invites:
            token = secrets.token_urlsafe(32)
            session.add(
                ArrivalLink(
                    invite_id=invite.id,
                    token_hash=hash_arrival_token(token),
                    delivered_via=LinkDelivery.PAPER,
                )
            )
            slips.append(
                ArrivalSlip(
                    booking_ref=invite.booking_ref, arrival_date=invite.arrival_date, token=token
                )
            )
    logger.info("arrival_day_slips_issued", count=len(slips))
    return slips


async def issue_slip(invite_id: uuid.UUID) -> ArrivalSlip:
    """Листок одной брони; прежний бумажный гаснет. Приглашения нет — ERR-PREARRIVAL-002."""
    token = await issue_arrival_link(invite_id, delivered_via=LinkDelivery.PAPER)
    async with session_scope() as session:
        invite = await session.get_one(ArrivalInvite, invite_id)
        return ArrivalSlip(
            booking_ref=invite.booking_ref, arrival_date=invite.arrival_date, token=token
        )


async def find_arrival_invites(booking: str) -> list[ArrivalInviteRead]:
    """Живые приглашения, чей номер брони кончается на `booking`, — поздние заезды первыми.

    Полный номер — тоже «последние знаки»: совпал ещё с одной бронью — выбирает человек.
    Больше `MAX_BOOKING_MATCHES` не отдаёт. Пустая строка — ничего.
    """
    await _links_config()
    suffix = booking.strip()
    if not suffix:
        return []
    async with session_scope() as session:
        invites = await session.scalars(
            select(ArrivalInvite)
            .where(
                ArrivalInvite.state == InviteState.EXPECTED,
                ArrivalInvite.booking_ref.iendswith(suffix, autoescape=True),
            )
            .order_by(ArrivalInvite.arrival_date.desc(), ArrivalInvite.booking_ref)
            .limit(MAX_BOOKING_MATCHES)
        )
        return [ArrivalInviteRead.model_validate(invite) for invite in invites]


async def arrival_entries(stay_id: uuid.UUID) -> frozenset[LinkDelivery]:
    """Какими ссылками заезда гость вошёл в проживание: листок, письмо; ни одной — пусто."""
    hashes = await guests_api.arrival_link_hashes(stay_id)
    if not hashes:
        return frozenset()
    async with session_scope() as session:
        found = await session.scalars(
            select(ArrivalLink.delivered_via)
            .where(ArrivalLink.token_hash.in_(list(hashes)))
            .distinct()
        )
        return frozenset(found)


async def _hotel_today() -> date:
    config = await _links_config()
    return utc_now().astimezone(config.tzinfo).date()


def _awaiting_on(day: date) -> tuple[ColumnElement[bool], ...]:
    """Живые заезды дня, чьё проживание сверка ещё не видела: заселённому листок печатают
    из карточки комнаты — там он уже есть."""
    return (
        ArrivalInvite.arrival_date == day,
        ArrivalInvite.state == InviteState.EXPECTED,
        ArrivalInvite.stay_seen_at.is_(None),
    )


def _has_paper_link() -> ColumnElement[bool]:
    return (
        select(ArrivalLink.id)
        .where(
            ArrivalLink.invite_id == ArrivalInvite.id,
            ArrivalLink.delivered_via == LinkDelivery.PAPER,
            ArrivalLink.revoked_at.is_(None),
        )
        .exists()
    )
