"""Исполнение денежной записки на карточке и в архиве (spec 0117 §5): шаги с действующими отметками
и вся история — каждая отметка со своим доказательством. Прав здесь нет, как и в `cards.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from hospitality.modules.memos.execution_models import ExecutionKind
from hospitality.modules.memos.execution_schemas import (
    ExecutionMarkRead,
    ExecutionRead,
    ExecutionStepRead,
)
from hospitality.modules.memos.execution_state import (
    Progress,
    document_number,
    mark_reason,
    mark_sealed_subject,
    row_subject,
)
from hospitality.modules.memos.executors import StepPeople
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.proofs import proof_fields
from hospitality.platform.staff_confirm import ConfirmationMethod, ConfirmationProof, ProofStatus
from hospitality.platform.staff_passkey_history import PasskeyHistory
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def read_execution(  # noqa: PLR0913 — запись, её свёртка и то, чем она проверяется
    memo: Memo,
    memo_hash: str,
    state: Progress | None,
    proofs: Sequence[ConfirmationProof],
    keys: dict[uuid.UUID, PasskeyHistory],
    people: StepPeople,
) -> ExecutionRead | None:
    """Ход исполнения (spec 0117 §5): шаги с действующими отметками и вся история; каждая отметка
    проверена против нынешнего содержимого, как строка листа, время — из доказательства."""
    if state is None:
        return None
    history: list[ExecutionMarkRead] = []
    for row, stored in zip(state.rows, proofs, strict=True):
        confirmed = row_subject(memo, memo_hash, row)
        checked = await proof_fields(confirmed, stored, row.user_id, keys)
        if mark_sealed_subject(row) != confirmed:
            logger.warning("memo_execution_subject_changed", memo_id=str(memo.id))
            checked["proof_status"] = ProofStatus.MISMATCH
        history.append(
            ExecutionMarkRead.model_validate(
                {
                    "seq": row.seq,
                    "step_key": row.step_key,
                    "kind": ExecutionKind(row.kind),
                    "number": document_number(row),
                    "reason": mark_reason(row),
                    "user_id": row.user_id,
                    "method": ConfirmationMethod(row.method),
                    "marked_at": stored.confirmed_at,
                    "signer_name": row.signer_name,
                    "signer_job_title": row.signer_job_title,
                    **checked,
                }
            )
        )
    by_seq = {mark.seq: mark for mark in history}
    steps = []
    for step in state.chain:
        done = state.done.get(step.key)
        steps.append(
            ExecutionStepRead(
                key=step.key,
                title=step.title,
                document=step.document,
                done=by_seq[done.seq] if done is not None else None,
                number=state.numbers.get(step.key),
                executor_ids=list(people.get(step.key, ())),
            )
        )
    return ExecutionRead(
        **state.summary().model_dump(), steps=steps, history=history, intact=state.intact
    )
