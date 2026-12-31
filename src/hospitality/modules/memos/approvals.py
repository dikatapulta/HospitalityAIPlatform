"""Подтверждения утверждающих после правки (spec 0095 §5.2, #1957): строки и шифртексты.

Записку мог подписать тот, кто её утверждает (`TenantConfig.memo_approver_ids`), а исправили её
после него — тогда у отеля была бы утверждена не та бумага, по которой платят. Поэтому редакция
заводит ему строку: он подтверждает её сам (`approving.py`), остальные подписавшие — нет. Строка —
снимок: снятый с настройки потом всё равно должен подтвердить. Правка самим утверждающим —
подтверждение и есть (`memo_revise`); так же и его подпись под последней редакцией, если он стоит на
следующем шаге (`close_own_approval`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Iterable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.codec import SEALED_SUBJECT, open_row, seal_row
from hospitality.modules.memos.models import Memo, MemoSignature, SignatureResponse
from hospitality.modules.memos.revision_models import MemoRevisionApproval
from hospitality.platform.staff_confirm import ConfirmationProof, ConfirmationSubject


async def approval_rows(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MemoRevisionApproval]]:
    """Подтверждения записок по id — по редакции, затем по сотруднику."""
    found: dict[uuid.UUID, list[MemoRevisionApproval]] = {memo_id: [] for memo_id in memo_ids}
    if found:
        for row in await session.scalars(
            select(MemoRevisionApproval)
            .where(MemoRevisionApproval.memo_id.in_(found))
            .order_by(MemoRevisionApproval.revision, MemoRevisionApproval.user_id)
        ):
            found[row.memo_id].append(row)
    return found


async def open_approvals(session: AsyncSession, memo_id: uuid.UUID) -> list[MemoRevisionApproval]:
    """Кто из утверждающих ещё не подтвердил последнюю редакцию."""
    rows = (await approval_rows(session, [memo_id]))[memo_id]
    return [row for row in rows if row.signed_at is None]


async def close_own_approval(
    session: AsyncSession, memo_id: uuid.UUID, user_id: uuid.UUID
) -> list[MemoRevisionApproval]:
    """Утверждающий подписал последнюю редакцию на своём следующем шаге (главбух на «Проверке» и
    «Решении») — второй раз её не подтверждает. Возвращает, кого ещё ждать."""
    waiting = await open_approvals(session, memo_id)
    for row in waiting:
        if row.user_id == user_id:
            await session.delete(row)
    return [row for row in waiting if row.user_id != user_id]


async def request_approvals(
    session: AsyncSession,
    memo: Memo,
    rows: Collection[MemoSignature],
    approver_ids: Collection[uuid.UUID],
    editor_id: uuid.UUID,
    number: int,
    now: datetime,
) -> list[uuid.UUID]:
    """Редакция `number` внесена: каждому утверждающему, кто уже подписал (автор — отправкой), —
    строка на неё; ждавшая прежнюю редакцию сдвигается на новую. Правивший подтвердил её правкой.
    Возвращает, кого ждать."""
    signed = {row.user_id for row in rows if row.response is SignatureResponse.SIGNED}
    waiting = {row.user_id: row for row in await open_approvals(session, memo.id)}
    own = waiting.pop(editor_id, None)
    if own is not None:
        await session.delete(own)
    for row in waiting.values():
        row.revision, row.requested_at = number, now
    asked = [
        user_id
        for user_id in dict.fromkeys(approver_ids)
        if user_id in signed and user_id != editor_id and user_id not in waiting
    ]
    session.add_all(
        MemoRevisionApproval(
            id=uuid.uuid4(),
            tenant_id=memo.tenant_id,
            memo_id=memo.id,
            user_id=user_id,
            revision=number,
            requested_at=now,
        )
        for user_id in asked
    )
    return [*waiting, *asked]


def seal_approval(
    row: MemoRevisionApproval, proof: ConfirmationProof, confirmed: ConfirmationSubject
) -> None:
    """Доказательство с подтверждённым предметом (sec#35), как у строки листа."""
    payload = {**proof.model_dump(mode="json"), SEALED_SUBJECT: confirmed.model_dump(mode="json")}
    row.proof_ciphertext = seal_row(
        row.tenant_id,
        MemoRevisionApproval.__tablename__,
        row.id,
        "proof_ciphertext",
        json.dumps(payload, ensure_ascii=False),
    )


def _payload(row: MemoRevisionApproval) -> str | None:
    blob = row.proof_ciphertext
    if blob is None:
        return None
    table = MemoRevisionApproval.__tablename__
    return open_row(row.tenant_id, table, row.id, "proof_ciphertext", blob)


def approval_proof(row: MemoRevisionApproval) -> ConfirmationProof | None:
    raw = _payload(row)
    return None if raw is None else ConfirmationProof.model_validate_json(raw)


def approval_subject(row: MemoRevisionApproval) -> ConfirmationSubject | None:
    """Предмет, запечатанный с доказательством; ещё не подтвердил — None."""
    raw = _payload(row)
    if raw is None:
        return None
    return ConfirmationSubject.model_validate(json.loads(raw)[SEALED_SUBJECT])
