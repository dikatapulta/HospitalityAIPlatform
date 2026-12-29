"""Чтение подписей смены: редакция под подпись, состав смены и подписи (spec 0103 §6, #1564).

Редакция под подпись — последняя замороженная, кроме исправлений после закрытия: у передачи
`frozen` это сама последняя, у `closed` — та, под которой смену закрыли (исправление новых
подписей не требует, §4). Поздняя подпись объявленного ложится к ней же. У `draft` подписывать
нечего: «Исправить» погасило подписи прежней редакции, у `paper` — смену передали на бумаге.
Редакция без состава (`roster` NULL — флаг отеля был выключен) не подписывается.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.shift_handover.blank import SIGNER_SIDES, SIGNERS_PER_SIDE
from hospitality.modules.shift_handover.models import (
    HandoverRevision,
    HandoverStatus,
    ShiftHandover,
)
from hospitality.modules.shift_handover.signature_models import HandoverSignature
from hospitality.modules.shift_handover.signature_schemas import Roster, SignatureRead
from hospitality.platform.field_encryption import decrypt_field, field_aad

SIGNABLE: Final = (HandoverStatus.FROZEN, HandoverStatus.CLOSED)
_EMPTY: Final = [None] * SIGNERS_PER_SIDE


def empty_roster() -> dict[str, list[str | None]]:
    return {side: list(_EMPTY) for side in SIGNER_SIDES}


def roster_read(revision: HandoverRevision) -> Roster | None:
    if revision.roster is None:
        return None
    ids = {
        side: tuple(uuid.UUID(value) if value else None for value in revision.roster[side])
        for side in SIGNER_SIDES
    }
    return Roster(out=ids["out"], into=ids["in"])


def signature_aad(signature: HandoverSignature, column: str) -> str:
    return field_aad(signature.tenant_id, HandoverSignature.__tablename__, signature.id, column)


async def signable_revision(
    session: AsyncSession, handover: ShiftHandover
) -> HandoverRevision | None:
    if handover.status not in SIGNABLE:
        return None
    revision = await session.scalar(
        select(HandoverRevision)
        .where(
            HandoverRevision.handover_id == handover.id,
            HandoverRevision.frozen_at.is_not(None),
            HandoverRevision.after_close.is_(False),
        )
        .order_by(HandoverRevision.number.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if revision is None or revision.roster is None:
        return None
    return revision


def signature_read(signature: HandoverSignature) -> SignatureRead:
    signer = json.loads(
        decrypt_field(signature.signer_ciphertext, signature_aad(signature, "signer_ciphertext"))
    )
    remark = signature.remark_ciphertext
    return SignatureRead(
        side=signature.side,
        user_id=signature.signer_user_id,
        name=signer["name"],
        job_title=signer["job_title"],
        method=signature.method,
        remark=(
            decrypt_field(remark, signature_aad(signature, "remark_ciphertext"))
            if remark is not None
            else None
        ),
        signed_at=signature.signed_at,
    )


async def signature_rows(
    session: AsyncSession, revision_ids: Sequence[uuid.UUID]
) -> list[HandoverSignature]:
    if not revision_ids:
        return []
    return list(
        await session.scalars(
            select(HandoverSignature)
            .where(HandoverSignature.revision_id.in_(revision_ids))
            .order_by(HandoverSignature.signed_at, HandoverSignature.id)
        )
    )


async def signatures_of(
    session: AsyncSession, revision: HandoverRevision
) -> tuple[SignatureRead, ...]:
    return tuple(signature_read(row) for row in await signature_rows(session, [revision.id]))
