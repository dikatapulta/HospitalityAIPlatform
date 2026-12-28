"""Образец подписи (spec 0077 §4): штрихи пальцем или снимок подписи на бумаге (§4.1),
действующий один на сотрудника; новый гасит прежний, а погашенный живёт, пока на него ссылается
лист. Без образца действие под именем не начинается (ERR-MEMO-003, `signing.py`, `demands.py`).
Образец ушедшего из отеля гасит проход ретеншна (§8, `revoke_departed_samples`).

Чей образец, решает вход: операции берут `staff`, а не id сотрудника, — задать подпись другому
нельзя никому.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import invalid_input, wrong_state
from hospitality.modules.memos.codec import drawing, seal_drawing
from hospitality.modules.memos.models import MemoSignatureSample
from hospitality.modules.memos.schemas import (
    SignatureDrawing,
    SignatureImage,
    SignatureSampleRead,
    SignatureStrokes,
)
from hospitality.platform.file_sandbox import SandboxFailedError, rebuild_signature_isolated
from hospitality.platform.file_signature import SignatureRejectedError
from hospitality.platform.files import ERR_FILE_STORAGE
from hospitality.platform.models import MembershipStatus, TenantMembership, User, UserStatus
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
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
    """Новый образец штрихами (§4)."""
    return await _replace_sample(staff, sample)


async def set_signature_photo(staff: StaffContext, data: bytes) -> uuid.UUID:
    """Новый образец снимком (§4.1): присланный PNG пересобирает песочница файлов, сам он не
    хранится. Не подпись — ERR-PLATFORM-002 с причиной `SignatureProblem`, образец прежний."""
    try:
        rebuilt = await rebuild_signature_isolated(data)
    except SignatureRejectedError as exc:
        logger.info("memo_signature_photo_rejected", reason=exc.problem.value, size_bytes=len(data))
        raise invalid_input("image", exc.problem.value) from None
    except SandboxFailedError as exc:
        logger.warning(
            "memo_signature_sandbox_failed", error_code=ERR_FILE_STORAGE, detail=str(exc)
        )
        raise AppError(
            code=ERR_FILE_STORAGE,
            message="Не удалось сохранить подпись. Попробуйте ещё раз чуть позже.",
            status_code=503,
        ) from None
    image = SignatureImage(png=rebuilt.png, width=rebuilt.width, height=rebuilt.height)
    return await _replace_sample(staff, image)


async def _replace_sample(staff: StaffContext, sample: SignatureDrawing) -> uuid.UUID:
    """Прежний образец гасится и живёт, пока на него ссылается лист."""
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
        row.strokes_ciphertext = seal_drawing(row, sample)
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:  # второй образец той же секунды из другой вкладки
            raise wrong_state() from exc
    kind = "photo" if isinstance(sample, SignatureImage) else "strokes"
    logger.info("memo_signature_sample_set", sample_id=str(row.id), kind=kind)
    return row.id


async def current_signature_sample(staff: StaffContext) -> SignatureSampleRead | None:
    async with session_scope() as session:
        row = await current_sample(session, staff.user_id)
        if row is None:
            return None
        return SignatureSampleRead(id=row.id, drawing=drawing(row), created_at=row.created_at)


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
