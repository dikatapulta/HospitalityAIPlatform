"""«Подтвердить» новую редакцию тем, кто записку утверждает (spec 0095 §5.2, #1957).

Он подписал раньше, записку после него исправили: без его подтверждения она не закрывается
(`advancing.advance_stage`). Два шага, как подпись (`signing.py`): предмет — действие
`memo_approve_revision` и хэш последней редакции; подтверждает он показанную ему — не последняя,
ERR-MEMO-002 `outdated`. Образца подписи не нужно, как у правки. Не согласен — не подтверждает:
записку отзывает автор. В логах — id, номер редакции, способ.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import ack_ids, load_sheet, outdated_revision, wrong_state
from hospitality.modules.memos.advancing import advance_stage
from hospitality.modules.memos.approvals import open_approvals, seal_approval
from hospitality.modules.memos.attachments import memo_attachments
from hospitality.modules.memos.codec import ACTION_APPROVE_REVISION, subject
from hospitality.modules.memos.editions import Frame, editions, revision_rows
from hospitality.modules.memos.models import Memo, MemoSignature, MemoStatus
from hospitality.modules.memos.pairing import StepHook, follow_step
from hospitality.modules.memos.revision_models import MemoRevisionApproval
from hospitality.modules.memos.route import route_of
from hospitality.modules.memos.schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.memos.signing import confirm_answer
from hospitality.platform.staff_confirm import (
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
)
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Когда редакция последняя: на доработке следующая правка ещё впереди.
APPROVABLE = (MemoStatus.SIGNING, MemoStatus.QUESTION)


async def _own_request(
    session: AsyncSession,
    staff: StaffContext,
    memo_id: uuid.UUID,
    revision: int,
    *,
    lock: bool = False,
) -> tuple[Memo, list[MemoSignature], list[MemoRevisionApproval], ConfirmationSubject]:
    """Записка, её неподтверждённые строки и что подтверждает сотрудник. Его строки нет или записка
    закрыта — ERR-MEMO-002, показана не последняя редакция — она же с `outdated`."""
    memo, rows, acks = await load_sheet(session, staff, memo_id, lock=lock)
    waiting = await open_approvals(session, memo.id)
    own = next((row for row in waiting if row.user_id == staff.user_id), None)
    if own is None or memo.status not in APPROVABLE:
        raise wrong_state()
    frame = Frame(route_of(rows), ack_ids(acks), await memo_attachments(session, memo))
    latest = editions(memo, frame, (await revision_rows(session, [memo.id]))[memo.id])[-1]
    if revision != latest.number:
        raise outdated_revision()
    if own.revision != latest.number:  # строку правили в базе: подтвердить нечего
        raise wrong_state()
    return memo, rows, waiting, subject(memo, ACTION_APPROVE_REVISION, latest.hash)


async def begin_revision_approval(
    staff: StaffContext, memo_id: uuid.UUID, revision: int
) -> ConfirmationRequest:
    """Открыть окно подтверждения; `revision` — номер показанной редакции."""
    async with session_scope() as session:
        _, _, _, confirmed = await _own_request(session, staff, memo_id, revision)
    return await begin_confirmation(staff, confirmed)


async def complete_revision_approval(
    staff: StaffContext,
    memo_id: uuid.UUID,
    revision: int,
    answer: PasskeyAnswer | PasswordAnswer,
    *,
    on_step: StepHook | None = None,
) -> MemoStatus:
    """Принять подтверждение; вернуть статус записки: ждала только его — она согласована или у
    следующего шага, и пара записки (`on_step`) узнаёт об этом в той же транзакции. Отказ
    подтверждения — ERR-AUTH-017; записка за это время изменилась — ERR-MEMO-002."""
    async with session_scope() as session:
        _, _, _, confirmed = await _own_request(session, staff, memo_id, revision)
    proof = await confirm_answer(staff, confirmed, answer)
    async with session_scope() as session:
        memo, rows, waiting, again = await _own_request(
            session, staff, memo_id, revision, lock=True
        )
        if again != confirmed:
            raise wrong_state()
        own = next(row for row in waiting if row.user_id == staff.user_id)
        own.method = proof.method.value
        seal_approval(own, proof, confirmed)
        own.signer_name, own.signer_job_title = await signer_identity(
            session, staff.user_id, staff.tenant_id
        )
        own.signed_at = proof.confirmed_at
        if memo.status is MemoStatus.SIGNING:
            advance_stage(memo, rows, proof.confirmed_at, approvals_open=len(waiting) > 1)
        memo.updated_at = proof.confirmed_at
        status = memo.status
        signers = [stop.user_id for stop in route_of(rows)]
        await follow_step(session, on_step, memo, signers, sent=False)
    logger.info(
        "memo_revision_approved",
        memo_id=str(memo_id),
        revision=revision,
        method=proof.method.value,
        status=status.value,
    )
    return status
