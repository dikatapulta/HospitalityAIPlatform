"""Ссылка заезда: выпуск и вход гостя по номеру комнаты (spec 0101 §4, ADR-033 п. 3).

Ссылка заезда — третье написание права проживания после кода и ссылки привязки
(ADR-008 §3). Живёт по адресу ссылки привязки; токен 256 бит, в БД — SHA-256.

Вход (`enter_by_arrival_link`), по шагам:
1. ссылка неизвестна, погашена или приглашение погасло — `expired`; заперта — `locked`;
2. до дня заезда по поясу отеля — `too_early`: ни сессии, ни модели, ни счёта попыток;
3. комната под лимитом по паре «отель, комната» — `locked` (ступень как у кода, но
   тратит её только неверный номер — канон ссылки привязки #415);
4. попытка занимает место в пределе ссылки ДО ответа `guests` — резерв атомарным
   `UPDATE … RETURNING` (канон входа в кабинет, `shared/ratelimit.py`, #1133): иначе
   параллельная пачка догадок видела бы незапертую ссылку и проходила мимо замка. Места
   нет: ссылка заперта — `locked`; занято попытками в пути (семья входит разом) — ждём
   их исхода, недолго;
5. `guests_api.attach_arrival_link`: не та комната — `wrong_room`, резерв остаётся
   попыткой, +1 ступень комнаты; резерв на пределе отеля запирает ссылку — `locked`.
   Иной исход резерв возвращает: проживания брони нет — `not_in_house` (но было и ушло —
   `expired`); код перевыпущен — ссылка гаснет, `expired`; иначе — сессия гостя `ok`.
   Сбой посреди входа резерв не возвращает: он считается неверной попыткой.
В логах — id приглашения, без брони и токена.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival.models import (
    ArrivalInvite,
    ArrivalLink,
    InviteState,
    LinkDelivery,
)
from hospitality.modules.prearrival.schemas import (
    ArrivalEntryOutcome,
    ArrivalLinkEntry,
    ArrivalLinkEntryResult,
)
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_prearrival_binding
from hospitality.shared.ratelimit import consume_rate_limit, peek_rate_limit
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_INVITE_NOT_FOUND = "ERR-PREARRIVAL-002"
ERR_PREARRIVAL_LINKS_DISABLED = "ERR-PREARRIVAL-003"

# Ступень лимита по паре «отель, комната»: ключ Redis и метка `guest_rate_limited_total`.
ROOM_LIMIT_SCOPE = "prearrival_room"

# Ожидание места в пределе ссылки, занятого попытками в пути: шаг и число шагов (до 2 с).
_RESERVE_STEP_SECONDS = 0.05
_RESERVE_STEPS = 40


def hash_arrival_token(token: str) -> str:
    """SHA-256 токена — тот же, что у ссылки привязки: хэш ложится и в `stay_bind_links`."""
    return hashlib.sha256(token.encode()).hexdigest()


def arrival_link_url(tenant_slug: str, token: str) -> str:
    """Адрес ссылки заезда — тот же, что у ссылки привязки (§4)."""
    return f"{get_settings().public_base_url.rstrip('/')}/w/{tenant_slug}/b/{token}"


def add_arrival_link(
    session: AsyncSession, invite_id: uuid.UUID, *, delivered_via: LinkDelivery
) -> tuple[uuid.UUID, str]:
    """Строка новой ссылки в открытой транзакции; вернуть её id и токен."""
    link_id, token = uuid.uuid4(), secrets.token_urlsafe(32)
    session.add(
        ArrivalLink(
            id=link_id,
            invite_id=invite_id,
            token_hash=hash_arrival_token(token),
            delivered_via=delivered_via,
        )
    )
    return link_id, token


async def issue_arrival_link(invite_id: uuid.UUID, *, delivered_via: LinkDelivery) -> str:
    """Выпустить ссылку заезда живого приглашения; вернуть токен — РОВНО ОДИН РАЗ.

    Бумажная гасит прежнюю бумажную (повторная печать), ссылку письма не трогает (§5).
    Ссылки выключены у отеля — ERR-PREARRIVAL-003; приглашения нет или оно погасло —
    ERR-PREARRIVAL-002.
    """
    await _links_config()
    async with session_scope() as session:
        invite = await session.get(ArrivalInvite, invite_id, with_for_update=True)
        if invite is None or invite.state != InviteState.EXPECTED:
            raise AppError(
                code=ERR_PREARRIVAL_INVITE_NOT_FOUND,
                message="Arrival invite does not exist or has expired",
                status_code=404,
            )
        if delivered_via == LinkDelivery.PAPER:
            await session.execute(
                update(ArrivalLink)
                .where(
                    ArrivalLink.invite_id == invite.id,
                    ArrivalLink.delivered_via == LinkDelivery.PAPER,
                    ArrivalLink.revoked_at.is_(None),
                )
                .values(revoked_at=utc_now())
            )
        _, token = add_arrival_link(session, invite.id, delivered_via=delivered_via)
    logger.info("arrival_link_issued", invite_id=str(invite_id), delivered_via=delivered_via.value)
    return token


async def enter_by_arrival_link(data: ArrivalLinkEntry) -> ArrivalLinkEntryResult:
    """Вход гостя по ссылке заезда и номеру комнаты (внутри `tenant_context`)."""
    config = await _links_config()
    token_hash = hash_arrival_token(data.token)
    room_number = data.room_number.strip()
    async with session_scope() as session:
        row = (
            await session.execute(
                select(ArrivalLink, ArrivalInvite)
                .join(ArrivalInvite, ArrivalInvite.id == ArrivalLink.invite_id)
                .where(ArrivalLink.token_hash == token_hash)
            )
        ).first()
    if row is None:
        return ArrivalLinkEntryResult(outcome=ArrivalEntryOutcome.EXPIRED)
    link, invite = row
    if link.revoked_at is not None or invite.state != InviteState.EXPECTED:
        return ArrivalLinkEntryResult(outcome=ArrivalEntryOutcome.EXPIRED)
    if link.locked_at is not None:
        return _finish(invite, ArrivalEntryOutcome.LOCKED)
    if utc_now().astimezone(config.tzinfo).date() < invite.arrival_date:
        return ArrivalLinkEntryResult(
            outcome=ArrivalEntryOutcome.TOO_EARLY, arrival_date=invite.arrival_date
        )
    if not await _room_has_budget(room_number):
        return _finish(invite, ArrivalEntryOutcome.LOCKED)
    limit = config.prearrival.room_attempts
    reserved = await _reserve_attempt(link.id, limit=limit)
    if reserved is None:
        return _finish(invite, ArrivalEntryOutcome.LOCKED)
    attached = await guests_api.attach_arrival_link(
        guests_api.ArrivalLinkAttach(
            token_hash=token_hash,
            booking_ref=invite.booking_ref,
            room_number=room_number,
            identity_kind=data.identity_kind,
            identity_external_id=data.identity_external_id,
            consent_version=data.consent_version,
            current_session_token=data.current_session_token,
        )
    )
    outcome = attached.outcome
    if outcome == guests_api.ArrivalAttachOutcome.WRONG_ROOM:
        await _spend_room_budget(room_number)
        if reserved < limit:
            return _finish(invite, ArrivalEntryOutcome.WRONG_ROOM)
        await _lock(link.id)
        return _finish(invite, ArrivalEntryOutcome.LOCKED)
    await _refund_attempt(link.id)
    if outcome == guests_api.ArrivalAttachOutcome.ATTACHED and attached.grant is not None:
        await _remember_attach(invite.id, attached.grant.stay_id)
        result = _finish(invite, ArrivalEntryOutcome.OK)
        return result.model_copy(update={"grant": attached.grant})
    if outcome == guests_api.ArrivalAttachOutcome.NOT_IN_HOUSE:
        if invite.attached_stay_id is None and invite.stay_seen_at is None:
            return _finish(invite, ArrivalEntryOutcome.NOT_IN_HOUSE)
        # Проживание брони было и закрылось — ссылка своё отслужила.
        return _finish(invite, ArrivalEntryOutcome.EXPIRED)
    await _revoke(link.id)
    return _finish(invite, ArrivalEntryOutcome.EXPIRED, metric="refused")


async def _links_config() -> TenantConfig:
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    if not config.prearrival.links_enabled:
        raise AppError(
            code=ERR_PREARRIVAL_LINKS_DISABLED,
            message="Arrival links are not enabled for this hotel",
            status_code=404,
        )
    return config


def _room_limit() -> tuple[int, int]:
    settings = get_settings()
    return (
        settings.guest_code_verify_rate_limit_attempts,
        settings.guest_code_verify_rate_limit_window_seconds,
    )


async def _room_has_budget(room_number: str) -> bool:
    limit, window_seconds = _room_limit()
    if limit <= 0:
        return True
    decision = await peek_rate_limit(
        ROOM_LIMIT_SCOPE,
        f"{current_tenant_id()}:{room_number}",
        limit=limit,
        window_seconds=window_seconds,
    )
    return not (decision.available and not decision.allowed)


async def _spend_room_budget(room_number: str) -> None:
    limit, window_seconds = _room_limit()
    if limit > 0:
        await consume_rate_limit(
            ROOM_LIMIT_SCOPE,
            f"{current_tenant_id()}:{room_number}",
            limit=limit,
            window_seconds=window_seconds,
        )


async def _reserve_attempt(link_id: uuid.UUID, *, limit: int) -> int | None:
    """Занять попытку в пределе ссылки до ответа `guests`; вернуть её номер, None — заперта.

    Номер — счёт ссылки вместе с этой попыткой: неверная с номером на пределе запирает
    ссылку. Место занято попытками в пути, а замка нет — ждём их исхода: верные номера
    вернут места, и семья, входящая разом, в предел не упрётся. Не дождались — `locked`:
    место держит сбой посреди входа или пачка, которая вот-вот ссылку запрёт.
    """
    for _ in range(_RESERVE_STEPS):
        async with session_scope() as session:
            reserved = await session.scalar(
                update(ArrivalLink)
                .where(
                    ArrivalLink.id == link_id,
                    ArrivalLink.locked_at.is_(None),
                    ArrivalLink.room_attempts < limit,
                )
                .values(room_attempts=ArrivalLink.room_attempts + 1)
                .returning(ArrivalLink.room_attempts)
            )
            if reserved is not None:
                return int(reserved)
            locked_at = await session.scalar(
                select(ArrivalLink.locked_at).where(ArrivalLink.id == link_id)
            )
        if locked_at is not None:
            return None
        await asyncio.sleep(_RESERVE_STEP_SECONDS)
    return None


async def _refund_attempt(link_id: uuid.UUID) -> None:
    """Вернуть резерв: исход не «не та комната» попыткой не считается."""
    async with session_scope() as session:
        await session.execute(
            update(ArrivalLink)
            .where(ArrivalLink.id == link_id, ArrivalLink.room_attempts > 0)
            .values(room_attempts=ArrivalLink.room_attempts - 1)
        )


async def _lock(link_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            update(ArrivalLink)
            .where(ArrivalLink.id == link_id, ArrivalLink.locked_at.is_(None))
            .values(locked_at=utc_now())
        )


async def _remember_attach(invite_id: uuid.UUID, stay_id: uuid.UUID) -> None:
    now = utc_now()
    async with session_scope() as session:
        invite = await session.get(ArrivalInvite, invite_id)
        if invite is not None:
            invite.attached_stay_id = invite.attached_stay_id or stay_id
            invite.attached_at = invite.attached_at or now
            invite.stay_seen_at = invite.stay_seen_at or now


async def _revoke(link_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            update(ArrivalLink)
            .where(ArrivalLink.id == link_id, ArrivalLink.revoked_at.is_(None))
            .values(revoked_at=utc_now())
        )


def _finish(
    invite: ArrivalInvite, outcome: ArrivalEntryOutcome, *, metric: str | None = None
) -> ArrivalLinkEntryResult:
    record_prearrival_binding(metric or outcome.value)
    logger.info("arrival_link_entry", invite_id=str(invite.id), outcome=metric or outcome.value)
    return ArrivalLinkEntryResult(outcome=outcome, arrival_date=invite.arrival_date)
