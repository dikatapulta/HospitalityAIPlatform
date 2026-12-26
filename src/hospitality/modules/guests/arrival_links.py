"""Ссылка заезда становится доступом гостя (spec 0101 §4, ADR-033 п. 3, ADR-008 §3).

Ссылку заезда выпускает модуль `prearrival` до заселения — на листке по брони или
в письме. Со дня заезда гость открывает её и называет номер комнаты; модуль `prearrival`
зовёт `attach_arrival_link` с бронью ссылки, и здесь — одной транзакцией:

1. активный Stay этой брони (`pms_booking_ref`) — нет ни одного: `not_in_house`, попытка
   не считается (снимок не пришёл, гость подселён к чужой брони, выехал);
2. среди них — Stay в названной комнате; нет: `wrong_room` — попытку считает `prearrival`;
3. код Stay перевыпускался — `refused`: перевыпуск — ответ на «гость потерял листок»,
   и ссылка, выданная до него, гаснет, как листок (проверка здесь, событий не нужно);
4. хэш ссылки — строкой `stay_bind_links` с `ask_room` (повтор — та же строка,
   `ON CONFLICT DO NOTHING`: два устройства разом не роняют вход); строка погашена —
   `refused`;
5. идентичность, сессия и запись о согласии — общим путём привязки
   (`_bind_identity_and_session`, P-12); живая сессия того же Stay в браузере оставляет
   гостя в прежнем диалоге (#223).

Дальше — канон ссылки привязки: срок — от Stay, выезд и перевыпуск кода гасят строку
(`_revoke_bind_links`). Каноническая привязка без комнаты (`start_guest_session_by_bind_link`)
строку с `ask_room` принимает только у браузера с живой сессией того же Stay.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Collection

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.guests.bindlink import _identity_of_live_session
from hospitality.modules.guests.models import Stay, StayAccessCode, StayBindLink, StayStatus
from hospitality.modules.guests.schemas import (
    ArrivalAttachOutcome,
    ArrivalLinkAttach,
    ArrivalLinkAttachResult,
    GuestSessionGrant,
)
from hospitality.modules.guests.service import _bind_identity_and_session
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def attach_arrival_link(data: ArrivalLinkAttach) -> ArrivalLinkAttachResult:
    """Привязать ссылку заезда к Stay её брони по номеру комнаты и начать сессию гостя.

    Тенант — из контекста (P-4). Номер комнаты сравнивается после обрезки пробелов —
    как при вводе кода. В логах — id Stay и исход, без брони, комнаты и токена.
    """
    room_number = data.room_number.strip()
    token = secrets.token_urlsafe(32)
    async with session_scope() as session:
        stays = list(
            await session.scalars(
                select(Stay).where(
                    Stay.pms_booking_ref == data.booking_ref,
                    Stay.status == StayStatus.CHECKED_IN,
                    Stay.check_out_at > utc_now(),
                )
            )
        )
        if not stays:
            return _rejected(ArrivalAttachOutcome.NOT_IN_HOUSE)
        stay = next((stay for stay in stays if stay.room_number == room_number), None)
        if stay is None:
            return _rejected(ArrivalAttachOutcome.WRONG_ROOM)
        # Перевыпуск гасит активный код UPDATE'ом: FOR SHARE на нём ставит перевыпуск,
        # начатый раньше, впереди этой проверки, а начатый позже — за вставкой строки ниже,
        # и его `_revoke_bind_links` её увидит. Без замка перевыпуск между проверкой
        # и вставкой оставлял бы ссылку живой.
        await session.execute(
            select(StayAccessCode.id)
            .where(StayAccessCode.stay_id == stay.id, StayAccessCode.revoked_at.is_(None))
            .with_for_update(read=True)
        )
        reissued = await session.scalar(
            select(
                exists().where(
                    StayAccessCode.stay_id == stay.id, StayAccessCode.revoked_at.is_not(None)
                )
            )
        )
        if reissued:
            return _rejected(ArrivalAttachOutcome.REFUSED, stay_id=stay.id)
        await session.execute(
            insert(StayBindLink)
            .values(stay_id=stay.id, token_hash=data.token_hash, ask_room=True)
            .on_conflict_do_nothing(index_elements=["tenant_id", "token_hash"])
        )
        link = await session.scalar(
            select(StayBindLink).where(StayBindLink.token_hash == data.token_hash)
        )
        if link is None or link.stay_id != stay.id or link.revoked_at is not None:
            return _rejected(ArrivalAttachOutcome.REFUSED, stay_id=stay.id)
        kept_external_id = (
            await _identity_of_live_session(
                session, data.current_session_token, stay=stay, kind=data.identity_kind
            )
            if data.current_session_token
            else None
        )
        identity, guest_session = await _bind_identity_and_session(
            session,
            stay,
            identity_kind=data.identity_kind,
            identity_external_id=kept_external_id or data.identity_external_id,
            consent_version=data.consent_version,
            token=token,
        )
    logger.info(
        "guest_session_started",
        stay_id=str(stay.id),
        guest_identity_id=str(identity.id),
        session_id=str(guest_session.id),
        via_arrival_link=True,
        kept_identity=kept_external_id is not None,
    )
    return ArrivalLinkAttachResult(
        outcome=ArrivalAttachOutcome.ATTACHED,
        grant=GuestSessionGrant(
            session_token=token,
            stay_id=stay.id,
            guest_identity_id=identity.id,
            room_number=stay.room_number,
        ),
    )


async def booking_refs_in_house(booking_refs: Collection[str]) -> frozenset[str]:
    """Брони из списка, у которых есть Stay в `checked_in`, — для сверки заездов (spec 0101 §4)."""
    if not booking_refs:
        return frozenset()
    async with session_scope() as session:
        refs = await session.scalars(
            select(Stay.pms_booking_ref)
            .where(
                Stay.pms_booking_ref.in_(list(booking_refs)),
                Stay.status == StayStatus.CHECKED_IN,
            )
            .distinct()
        )
        return frozenset(ref for ref in refs if ref is not None)


async def existing_stay_ids(stay_ids: Collection[uuid.UUID]) -> frozenset[uuid.UUID]:
    """Stay из списка, ещё не удалённые ретеншном, — для срока приглашения от выезда."""
    if not stay_ids:
        return frozenset()
    async with session_scope() as session:
        found = await session.scalars(select(Stay.id).where(Stay.id.in_(list(stay_ids))))
        return frozenset(found)


async def arrival_link_hashes(stay_id: uuid.UUID) -> frozenset[str]:
    """Хэши ссылок заезда, которыми гость вошёл в это проживание, — для карточки (spec 0101 §5).

    Строка с `ask_room` появляется только при входе (`attach_arrival_link`); погашенная
    перевыпуском кода тоже считается: гость этой ссылкой вошёл."""
    async with session_scope() as session:
        hashes = await session.scalars(
            select(StayBindLink.token_hash).where(
                StayBindLink.stay_id == stay_id, StayBindLink.ask_room.is_(True)
            )
        )
        return frozenset(hashes)


def _rejected(
    outcome: ArrivalAttachOutcome, *, stay_id: uuid.UUID | None = None
) -> ArrivalLinkAttachResult:
    logger.info(
        "arrival_link_attach_rejected",
        outcome=outcome.value,
        stay_id=str(stay_id) if stay_id is not None else None,
    )
    return ArrivalLinkAttachResult(outcome=outcome)
