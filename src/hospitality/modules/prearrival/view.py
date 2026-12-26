"""Что показать по ссылке заезда при её открытии (spec 0101 §4) — только чтение.

Открытие страницы ничего не меняет и не считает: попытки, метрику и сессию ведёт вход
гостя (`links.enter_by_arrival_link`). Чужая или обычная ссылка с листка — `None`:
у неё своя страница привязки.
"""

from __future__ import annotations

from sqlalchemy import select

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival.forms import offered_form
from hospitality.modules.prearrival.links import (
    ERR_PREARRIVAL_LINKS_DISABLED,
    _links_config,
    hash_arrival_token,
)
from hospitality.modules.prearrival.models import ArrivalInvite, ArrivalLink, InviteState
from hospitality.modules.prearrival.schemas import ArrivalLinkState, ArrivalLinkView
from hospitality.platform.config import TENANT_NOT_CONFIGURED_ERROR_CODE
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError


async def view_arrival_link(
    token: str, *, current_session_token: str | None = None
) -> ArrivalLinkView | None:
    """Состояние ссылки заезда для страницы гостя (внутри `tenant_context`).

    None — это не ссылка заезда этого отеля или ссылки у отеля выключены.
    `room_known` — у браузера живая сессия проживания этой же брони: номер комнаты
    он не вводит (§4 п. 4).
    """
    try:
        config = await _links_config()
    except AppError as error:
        if error.code not in (ERR_PREARRIVAL_LINKS_DISABLED, TENANT_NOT_CONFIGURED_ERROR_CODE):
            raise
        return None
    async with session_scope() as session:
        row = (
            await session.execute(
                select(ArrivalLink, ArrivalInvite)
                .join(ArrivalInvite, ArrivalInvite.id == ArrivalLink.invite_id)
                .where(ArrivalLink.token_hash == hash_arrival_token(token))
            )
        ).first()
    if row is None:
        return None
    link, invite = row
    if link.revoked_at is not None or invite.state != InviteState.EXPECTED:
        return ArrivalLinkView(state=ArrivalLinkState.EXPIRED, arrival_date=invite.arrival_date)
    if link.locked_at is not None:
        return ArrivalLinkView(state=ArrivalLinkState.LOCKED, arrival_date=invite.arrival_date)
    if utc_now().astimezone(config.tzinfo).date() < invite.arrival_date:
        return ArrivalLinkView(
            state=ArrivalLinkState.TOO_EARLY,
            arrival_date=invite.arrival_date,
            form=offered_form(config.prearrival),
        )
    return ArrivalLinkView(
        state=ArrivalLinkState.OPEN,
        arrival_date=invite.arrival_date,
        room_known=await _is_booking_session(current_session_token, invite.booking_ref),
    )


async def _is_booking_session(session_token: str | None, booking_ref: str) -> bool:
    """Живая ли у браузера сессия проживания этой брони."""
    if not session_token:
        return False
    active = await guests_api.resolve_session(session_token)
    if active is None:
        return False
    stay = await guests_api.get_active_stay(active.stay_id)
    return stay is not None and stay.pms_booking_ref == booking_ref
