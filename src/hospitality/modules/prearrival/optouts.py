"""Отказ от писем до заезда (spec 0101 §4, §6, §7).

В `arrival_optouts` — только HMAC адреса ключом отеля (`platform/field_encryption.field_hmac`):
по адресу из отчёта отказ узнаётся, а из таблицы адрес не прочесть. Отказаться гость может
токеном любой ссылки заезда брони, по которой письмо отправляли: адреса страница не знает
и не спрашивает — его HMAC лежит в приглашении. Отказ действует и у погашенной ссылки, пока
приглашение не удалил ретеншн, и саму ссылку не гасит. Повтор — ноль действий (P-8).

Ключ HMAC — производный от `FILE_ENCRYPTION_KEY`: сменился он — прежние отказы не совпадут ни
с одним адресом, и письма ушли бы тем, кто просил не писать. Поэтому `optout_key_holds`
сверяет отпечаток ключа, запомненный первым проходом: не совпал — письма отеля стоят до слова
основателя (docs/runbooks/secrets.md).
"""

from __future__ import annotations

import enum
import hmac
import uuid
from collections.abc import Collection
from typing import Any, Final, cast

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.prearrival.links import hash_arrival_token
from hospitality.modules.prearrival.models import (
    ArrivalInvite,
    ArrivalLink,
    ArrivalOptout,
    PrearrivalSyncState,
)
from hospitality.platform.field_encryption import field_hmac
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_prearrival_optout
from hospitality.shared.ports.mailbox import normalize_address
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_PURPOSE: Final = "prearrival-optout"
# Не адрес — с адресом гостя не совпадёт.
_KEY_CHECK: Final = "key-check"


class LetterOptout(enum.StrEnum):
    """Что с письмами на адрес, куда ушла ссылка, — опора страницы отказа."""

    AVAILABLE = "available"
    DONE = "done"
    # Ссылки нет, приглашение удалено или письма по нему не отправляли.
    UNKNOWN = "unknown"


def address_hmac(address: str) -> str:
    """HMAC адреса текущего отеля; регистр и пробелы по краям не важны."""
    return field_hmac(normalize_address(address), tenant_id=current_tenant_id(), purpose=_PURPOSE)


async def optout_key_holds() -> bool:
    """Тот ли ключ, которым писались отказы; первый вызов запоминает отпечаток."""
    tenant_id = current_tenant_id()
    try:
        check = field_hmac(_KEY_CHECK, tenant_id=tenant_id, purpose=_PURPOSE)
    except AppError:  # ключа на контуре нет — отказы не прочесть
        return False
    async with session_scope() as session:
        state = await session.get(PrearrivalSyncState, tenant_id, with_for_update=True)
        if state is None:
            return False
        if state.letters_key_check is None:
            state.letters_key_check = check
        return hmac.compare_digest(state.letters_key_check, check)


async def opted_out(session: AsyncSession, hmacs: Collection[str]) -> set[str]:
    """Какие из этих HMAC — в отказах отеля."""
    return set(
        await session.scalars(
            select(ArrivalOptout.email_hmac).where(ArrivalOptout.email_hmac.in_(hmacs))
        )
    )


async def letter_optout_status(token: str) -> LetterOptout:
    """Что показать на странице отказа; ничего не меняет (внутри `tenant_context`)."""
    async with session_scope() as session:
        found = await _invite_hmac(session, token)
        if found is None:
            return LetterOptout.UNKNOWN
        return LetterOptout.DONE if await opted_out(session, [found[1]]) else LetterOptout.AVAILABLE


async def opt_out_of_letters(token: str) -> LetterOptout:
    """Отказ по ссылке из письма: адрес больше не получит писем до заезда этого отеля."""
    async with session_scope() as session:
        found = await _invite_hmac(session, token)
        if found is None:
            return LetterOptout.UNKNOWN
        invite_id, email_hmac = found
        added = await _insert(session, email_hmac)
    if added:
        record_prearrival_optout()
        logger.info("arrival_letters_opted_out", invite_id=str(invite_id))
    return LetterOptout.DONE


async def add_letter_optout(address: str) -> bool:
    """Отказ по адресу — гость попросил на ресепшене; False — уже был."""
    email_hmac = address_hmac(address)
    async with session_scope() as session:
        return await _insert(session, email_hmac)


async def remove_letter_optout(address: str) -> bool:
    """Удалить отказ по обращению гостя (§7); False — отказа не было."""
    email_hmac = address_hmac(address)
    async with session_scope() as session:
        result = await session.execute(
            delete(ArrivalOptout).where(ArrivalOptout.email_hmac == email_hmac)
        )
    return bool(cast("CursorResult[Any]", result).rowcount)


async def _invite_hmac(session: AsyncSession, token: str) -> tuple[uuid.UUID, str] | None:
    row = (
        await session.execute(
            select(ArrivalInvite.id, ArrivalInvite.email_hmac)
            .join(ArrivalLink, ArrivalLink.invite_id == ArrivalInvite.id)
            .where(ArrivalLink.token_hash == hash_arrival_token(token))
        )
    ).first()
    return None if row is None or row.email_hmac is None else (row.id, row.email_hmac)


async def _insert(session: AsyncSession, email_hmac: str) -> bool:
    result = await session.execute(
        insert(ArrivalOptout)
        .values(tenant_id=current_tenant_id(), email_hmac=email_hmac)
        .on_conflict_do_nothing(index_elements=["tenant_id", "email_hmac"])
    )
    return bool(cast("CursorResult[Any]", result).rowcount)
