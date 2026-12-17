"""Образец подписи (spec 0077 §4): штрихи пальцем, действующий один на сотрудника; новый гасит
прежний, а погашенный живёт, пока на него ссылается лист. Без образца действие под именем не
начинается (ERR-MEMO-003, `signing.py`, `demands.py`). Образец ушедшего из отеля гасит
проход ретеншна (§8, `revoke_departed_samples`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import wrong_state
from hospitality.modules.memos.codec import seal_strokes, strokes
from hospitality.modules.memos.models import MemoSignatureSample
from hospitality.modules.memos.schemas import SignatureSampleRead, SignatureStrokes
from hospitality.platform.models import MembershipStatus, TenantMembership, User, UserStatus
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def current_sample(session: AsyncSession, user_id: uuid.UUID) -> MemoSignatureSample | None:
    sample: MemoSignatureSample | None = await session.scalar(
        select(MemoSignatureSample).where(
            MemoSignatureSample.user_id == user_id, MemoSignatureSample.revoked_at.is_(None)
        )
    )
    return sample


async def set_signature_sample(staff: StaffContext, sample: SignatureStrokes) -> uuid.UUID:
    """Новый образец подписи (§4): прежний гасится и живёт, пока на него ссылается лист."""
    async with session_scope() as session:
        await session.execute(
            update(MemoSignatureSample)
            .where(
                MemoSignatureSample.user_id == staff.user_id,
                MemoSignatureSample.revoked_at.is_(None),
            )
            .values(revoked_at=utc_now())
        )
        row = MemoSignatureSample(id=uuid.uuid4(), tenant_id=staff.tenant_id, user_id=staff.user_id)
        row.strokes_ciphertext = seal_strokes(row, sample)
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:  # второй образец той же секунды из другой вкладки
            raise wrong_state() from exc
    logger.info("memo_signature_sample_set", sample_id=str(row.id))
    return row.id


async def current_signature_sample(staff: StaffContext) -> SignatureSampleRead | None:
    async with session_scope() as session:
        row = await current_sample(session, staff.user_id)
        if row is None:
            return None
        return SignatureSampleRead(id=row.id, strokes=strokes(row), created_at=row.created_at)


async def revoke_signature_sample(user_id: uuid.UUID) -> bool:
    """«Сбросить подпись» (§4): образец сотрудника гаснет; права проверяет кабинет (PR 4)."""
    async with session_scope() as session:
        result = await session.execute(
            update(MemoSignatureSample)
            .where(
                MemoSignatureSample.user_id == user_id,
                MemoSignatureSample.revoked_at.is_(None),
            )
            .values(revoked_at=utc_now())
            .returning(MemoSignatureSample.id)
        )
        revoked = result.first() is not None
    logger.info("memo_signature_sample_revoked", user_id=str(user_id), revoked=revoked)
    return revoked


async def revoke_departed_samples(session: AsyncSession) -> int:
    """Погасить действующие образцы тех, кто в этом отеле больше не работает (§8, sec#46):
    учётка отключена или стёрта, членство в отеле отозвано. Погашенный живёт, пока на него
    ссылается лист; без ссылок его удаляет тот же проход. Под `tenant_context`: RLS
    оставляет строки текущего отеля. Вернуть число погашенных."""
    works_here = exists().where(
        TenantMembership.user_id == MemoSignatureSample.user_id,
        TenantMembership.tenant_id == MemoSignatureSample.tenant_id,
        TenantMembership.status == MembershipStatus.ACTIVE,
        User.id == MemoSignatureSample.user_id,
        User.status == UserStatus.ACTIVE,
    )
    result = await session.execute(
        update(MemoSignatureSample)
        .where(MemoSignatureSample.revoked_at.is_(None), ~works_here)
        .values(revoked_at=utc_now())
        .returning(MemoSignatureSample.id)
    )
    return len(result.all())
