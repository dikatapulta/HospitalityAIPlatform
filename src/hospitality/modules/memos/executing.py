"""«Исполнено» и исправления (spec 0117 §5, ADR-038, #1883): отметки бухгалтерии после последней
подписи. Деньги двигает человек в учётной системе, здесь — кто, когда и по какому документу (P-9).

Два шага, как подпись (`signing.py`): `begin_execution` проверяет право и состояние и открывает
вызов `staff_confirm`; `complete_execution` принимает ответ и под блокировкой записи сверяет, что
подтверждённое не изменилось, — иначе ERR-MEMO-002. Действие одно, `memo_done`; подтверждаемое
сверх содержимого записки — шаг, вид, номер, причина и место отметки в истории. Образца подписи
не нужно, как у ознакомления.

Кто вправе:
- «Исполнено» и «Снять с исполнения» — любой из людей открытого шага, и автор записки тоже: платить
  ли, решили подписавшие, а чужая подпись под денежной запиской есть всегда (`author_only`);
- «Исправить номер» и «Снять отметку» — кто поставил отметку, а если его на шаге больше нет —
  нынешние люди шага.
«Снять отметку» — пока не отмечен следующий шаг и пока шаг есть в настройке: открытую на нём
записку иначе никто бы не увидел. «Снять с исполнения» — пока деньги не выданы. Шаг отметил коллега
— отказ называет, кто и когда (`already_marked`): записка у опоздавшего уже ушла.

В логах — id, шаг, вид; без номеров, причин и имён (§7).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    ERR_MEMO_NOT_FOUND,
    ERR_MEMO_WRONG_STATE,
    ack_ids,
    invalid_input,
    load_sheet,
    not_found,
    wrong_state,
)
from hospitality.modules.memos.attachments import memo_attachments
from hospitality.modules.memos.codec import ACTION_DONE, subject
from hospitality.modules.memos.editions import Frame, editions, revision_rows
from hospitality.modules.memos.execution_models import ExecutionKind, MemoExecution
from hospitality.modules.memos.execution_schemas import ExecutionIntent, ExecutionOutcome
from hospitality.modules.memos.execution_state import (
    Progress,
    execution_rows,
    mark_parts,
    progress,
    seal_mark,
)
from hospitality.modules.memos.executors import StepPeople, step_people
from hospitality.modules.memos.models import Memo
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
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Отметки людей открытого шага; остальные две — о шаге уже отмеченном.
_ON_OPEN_STEP: Final = (ExecutionKind.DONE, ExecutionKind.CANCELLED)


@dataclass(frozen=True)
class _Prepared:
    memo: Memo
    subject: ConfirmationSubject
    state: Progress
    seq: int


def _already_marked(row: MemoExecution) -> AppError:
    """Шаг уже отметил коллега: кто — должностью, без неё именем, — и когда; текст — у кабинета."""
    return AppError(
        code=ERR_MEMO_WRONG_STATE,
        message="The step has already been marked by a colleague — reload the page",
        status_code=409,
        details=[
            {
                "field": "step_key",
                "reason": "already_marked",
                "who": row.signer_job_title or row.signer_name,
                "at": row.marked_at.isoformat(),
            }
        ],
    )


async def _marked_meanwhile(
    session: AsyncSession,
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: ExecutionIntent,
    people: StepPeople,
) -> AppError | None:
    """Записку он только что видел: стоит на шаге, а тот уже отметил коллега — и она ушла.
    None — отметки шага нет или он на нём не стоит."""
    step_key = intent.step_key
    if intent.kind not in _ON_OPEN_STEP or staff.user_id not in people.get(step_key, ()):
        return None
    last = await session.scalar(
        select(MemoExecution)
        .where(
            MemoExecution.memo_id == memo_id,
            MemoExecution.step_key == step_key,
            MemoExecution.kind != ExecutionKind.CORRECTED.value,
        )
        .order_by(MemoExecution.seq.desc())
        .limit(1)
    )
    if last is None:
        return None
    return _already_marked(last) if last.kind == ExecutionKind.DONE.value else wrong_state()


def _check(
    staff: StaffContext, state: Progress, people: StepPeople, intent: ExecutionIntent
) -> None:
    """Право и состояние для этой отметки. Права нет — ERR-MEMO-001, как у чужой записи: кнопки
    у него нет; не то состояние — ERR-MEMO-002; номер — ERR-PLATFORM-002."""
    step = state.step(intent.step_key)
    if step is None:
        raise not_found()
    on_step = staff.user_id in people.get(step.key, ())
    if intent.kind in _ON_OPEN_STEP:
        if not on_step:
            raise not_found()
        if state.open_step != step:
            earlier = state.done.get(step.key)
            if earlier is not None and earlier.user_id != staff.user_id:
                raise _already_marked(earlier)
            raise wrong_state()
        if intent.kind is ExecutionKind.CANCELLED:
            if state.paid:
                raise wrong_state()
            return
        if step.document is not None and intent.number is None:
            raise invalid_input("number", "number_required")
        if step.document is None and intent.number is not None:
            raise invalid_input("number", "number_not_expected")
        return
    marked = state.done.get(step.key)
    if marked is None:
        raise wrong_state() if on_step else not_found()
    replaced = on_step and marked.user_id not in people.get(step.key, ())
    if marked.user_id != staff.user_id and not replaced:
        raise not_found()
    if intent.kind is ExecutionKind.REOPENED:
        if state.cancelled or state.last_done != step or step.key not in people:
            raise wrong_state()
        return
    if step.document is None:
        raise invalid_input("number", "number_not_expected")
    if intent.number == state.numbers.get(step.key):
        raise invalid_input("number", "same_number")


async def _prepare(
    session: AsyncSession,
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: ExecutionIntent,
    people: StepPeople,
    *,
    lock: bool = False,
) -> _Prepared:
    try:
        memo, rows, acks = await load_sheet(session, staff, memo_id, lock=lock)
    except AppError as exc:
        if exc.code != ERR_MEMO_NOT_FOUND:
            raise
        late = await _marked_meanwhile(session, staff, memo_id, intent, people)
        if late is None:
            raise
        raise late from None
    state = progress(memo, (await execution_rows(session, [memo.id]))[memo.id])
    if state is None:
        raise not_found()
    _check(staff, state, people, intent)
    frame = Frame(route_of(rows), ack_ids(acks), await memo_attachments(session, memo))
    chain = editions(memo, frame, (await revision_rows(session, [memo.id]))[memo.id])
    seq = max((row.seq for row in state.rows), default=0) + 1
    parts = mark_parts(intent.step_key, intent.kind, intent.number, intent.reason, seq)
    return _Prepared(memo, subject(memo, ACTION_DONE, chain[-1].hash, *parts), state, seq)


async def begin_execution(
    staff: StaffContext, memo_id: uuid.UUID, intent: ExecutionIntent
) -> ConfirmationRequest:
    """Открыть окно подтверждения отметки: право, шаг и номер — до вызова."""
    people = await step_people(staff.tenant_id)
    async with session_scope() as session:
        prepared = await _prepare(session, staff, memo_id, intent, people)
    return await begin_confirmation(staff, prepared.subject)


async def complete_execution(
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: ExecutionIntent,
    answer: PasskeyAnswer | PasswordAnswer,
) -> ExecutionOutcome:
    """Принять подтверждение и записать отметку; вернуть, где записка теперь и чья очередь.

    Отказ подтверждения — ERR-AUTH-017 (ERR-AUTH-006 — бюджет пароля); шаг за это время отметили
    или записка изменилась — ERR-MEMO-002, подтверждение при этом израсходовано."""
    people = await step_people(staff.tenant_id)
    async with session_scope() as session:
        prepared = await _prepare(session, staff, memo_id, intent, people)
    proof = await confirm_answer(staff, prepared.subject, answer)
    people = await step_people(staff.tenant_id)
    async with session_scope() as session:
        again = await _prepare(session, staff, memo_id, intent, people, lock=True)
        if again.subject != prepared.subject:
            raise wrong_state()
        memo = again.memo
        name, job_title = await signer_identity(session, staff.user_id, staff.tenant_id)
        row = MemoExecution(
            id=uuid.uuid4(),
            tenant_id=memo.tenant_id,
            memo_id=memo.id,
            seq=again.seq,
            step_key=intent.step_key,
            kind=intent.kind.value,
            user_id=staff.user_id,
            method=proof.method.value,
            signer_name=name,
            signer_job_title=job_title,
            marked_at=proof.confirmed_at,
        )
        seal_mark(row, intent.number, intent.reason, proof, again.subject)
        session.add(row)
        state = progress(memo, [*again.state.rows, row])
        assert state is not None and memo.number is not None  # согласованная записка отправлена
        memo.execution_step = None if state.open_step is None else state.open_step.key
        memo.updated_at = proof.confirmed_at
        marked = state.step(intent.step_key)
        assert marked is not None  # `_check` пустил только шаг цепочки
        outcome = ExecutionOutcome(
            **state.summary().model_dump(),
            number=memo.number,
            kind=intent.kind,
            marked_step_title=marked.title,
            author_id=memo.author_id,
            executor_ids=list(people.get(memo.execution_step or "", ())),
        )
    logger.info(
        "memo_execution_marked",
        memo_id=str(memo_id),
        step=intent.step_key,
        kind=intent.kind.value,
        seq=again.seq,
        method=proof.method.value,
        state=outcome.state.value,
    )
    return outcome
