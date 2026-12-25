"""Общие шаги записи передачи: замок, открытие смены, новая редакция копией прежней.

Замок — строка передачи (`SELECT … FOR UPDATE`): правка поля, фиксация, «Исправить» и закрытие
одной передачи идут по очереди, повтор из второй вкладки видит уже новое состояние.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.shift_handover.access import Desk
from hospitality.modules.shift_handover.errors import not_found
from hospitality.modules.shift_handover.models import (
    HandoverLine,
    HandoverRevision,
    HandoverStatus,
    SheetKind,
    ShiftHandover,
)
from hospitality.modules.shift_handover.reading import (
    aad,
    handover_read,
    latest_revision,
    lines_of,
    store_texts,
    texts_of,
)
from hospitality.modules.shift_handover.schemas import HandoverRead
from hospitality.modules.shift_handover.signature_reading import signable_revision, signatures_of
from hospitality.platform.field_encryption import encrypt_field
from hospitality.shared.db import utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def locked(session: AsyncSession, handover_id: uuid.UUID) -> ShiftHandover:
    handover = await session.scalar(
        select(ShiftHandover)
        .where(ShiftHandover.id == handover_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if handover is None:
        raise not_found()
    return handover


async def read_in_session(
    session: AsyncSession, desk: Desk, handover: ShiftHandover
) -> HandoverRead:
    await session.flush()
    revision = await latest_revision(session, handover.id)
    signable = await signable_revision(session, handover)
    signed = (signable.number, await signatures_of(session, signable)) if signable else None
    lines = await lines_of(session, revision.id)
    return handover_read(handover, revision, lines, desk.config, signed)


def new_revision(
    handover_id: uuid.UUID, number: int, user_id: uuid.UUID, kind: SheetKind = SheetKind.MATCH
) -> HandoverRevision:
    now = utc_now()
    return HandoverRevision(
        id=uuid.uuid4(),
        tenant_id=current_tenant_id(),
        handover_id=handover_id,
        number=number,
        kind=kind,
        created_by_user_id=user_id,
        created_at=now,
        updated_at=now,
        after_close=False,
    )


async def ensure(
    session: AsyncSession,
    staff: StaffContext,
    shift_date: date,
    shift_key: str,
    on_create: Callable[[AsyncSession, HandoverRevision], Awaitable[None]] | None = None,
) -> ShiftHandover:
    """Передача смены под замком, с черновиком; гонка двух открытий — одна строка.
    `on_create` дополняет черновик новой передачи — состав смены по умолчанию (`roster`)."""
    created = await session.scalar(
        insert(ShiftHandover)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            shift_date=shift_date,
            shift_key=shift_key,
            status=HandoverStatus.DRAFT,
            created_by_user_id=staff.user_id,
            created_at=utc_now(),
        )
        .on_conflict_do_nothing(constraint="uq_shift_handovers_tenant_id_shift")
        .returning(ShiftHandover.id)
    )
    if created is not None:
        draft = new_revision(created, 1, staff.user_id)
        session.add(draft)
        if on_create is not None:
            await on_create(session, draft)
        logger.info("shift_handover.opened", handover_id=str(created), shift_key=shift_key)
    handover = await session.scalar(
        select(ShiftHandover)
        .where(ShiftHandover.shift_date == shift_date, ShiftHandover.shift_key == shift_key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert handover is not None
    return handover


async def copy_revision(
    session: AsyncSession,
    source: HandoverRevision,
    user_id: uuid.UUID,
    *,
    reason: str | None,
    after_close: bool = False,
) -> HandoverRevision:
    """Следующая редакция — черновик с теми же видом, текстами, строками и отметкой
    «из Opera»; причина исправления — шифртекстом. Прежняя редакция остаётся как есть.
    У подтянутой из Opera черновик — в виде «Не сходится»: вид снова ставит фиксация."""
    pulled = source.pms_taken_at is not None
    kind = SheetKind.MISMATCH if pulled else source.kind
    revision = new_revision(source.handover_id, source.number + 1, user_id, kind)
    revision.after_close = after_close
    revision.roster = source.roster
    revision.pms_business_date = source.pms_business_date
    revision.pms_taken_at = source.pms_taken_at
    store_texts(revision, texts_of(source))
    if reason:
        revision.correction_reason_ciphertext = encrypt_field(
            reason, aad(revision, "correction_reason_ciphertext")
        )
    session.add(revision)
    await session.flush()
    now = utc_now()
    for line in await lines_of(session, source.id):
        session.add(
            HandoverLine(
                id=uuid.uuid4(),
                tenant_id=line.tenant_id,
                revision_id=revision.id,
                source=line.source,
                key=line.key,
                amount=line.amount,
                quantity=line.quantity,
                currency=line.currency,
                origin=line.origin,
                updated_by_user_id=user_id,
                updated_at=now,
            )
        )
    return revision
