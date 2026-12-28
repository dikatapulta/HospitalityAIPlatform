"""Ход исполнения записки из её отметок (spec 0117 §5, #1883): чистая свёртка строк
`memo_executions` по снимку цепочки и шифртексты строк.

Состояние выводится только здесь. `memos.execution_step` — его копия для выборки «Ждут меня»:
разошлась с отметками или в `seq` пропуск — `intact` False, строку правили в базе.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.codec import (
    ACTION_DONE,
    SEALED_SUBJECT,
    memo_form,
    open_row,
    seal_row,
    subject,
)
from hospitality.modules.memos.execution_models import ExecutionKind, MemoExecution
from hospitality.modules.memos.execution_schemas import (
    ExecutionState,
    ExecutionStepRecord,
    ExecutionSummary,
    MarkEvent,
)
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.platform.staff_confirm import ConfirmationProof, ConfirmationSubject

# Общее подтверждение мероприятия — рядом с доказательством отметки (`MarkEvent`).
_SEALED_EVENT: Final = "sealed_event"


async def execution_rows(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MemoExecution]]:
    """Отметки записок по id — по порядку."""
    found: dict[uuid.UUID, list[MemoExecution]] = {memo_id: [] for memo_id in memo_ids}
    if found:
        for row in await session.scalars(
            select(MemoExecution)
            .where(MemoExecution.memo_id.in_(found))
            .order_by(MemoExecution.seq)
        ):
            found[row.memo_id].append(row)
    return found


@dataclass(frozen=True)
class Progress:
    """Где исполнение: цепочка снимка, действующие отметки шагов с нынешними номерами, открытый
    шаг (None — исполнена или снята) и с какого времени он ждёт."""

    chain: tuple[ExecutionStepRecord, ...]
    rows: Sequence[MemoExecution]
    open_step: ExecutionStepRecord | None
    since: datetime | None
    intact: bool
    done: dict[str, MemoExecution] = field(default_factory=dict)
    numbers: dict[str, str | None] = field(default_factory=dict)
    cancelled: bool = False

    def step(self, key: str) -> ExecutionStepRecord | None:
        return next((step for step in self.chain if step.key == key), None)

    @property
    def last_done(self) -> ExecutionStepRecord | None:
        """Последний отмеченный шаг: только с него отметку и снимают."""
        marked = [step for step in self.chain if step.key in self.done]
        return marked[-1] if marked else None

    @property
    def paid(self) -> bool:
        """Деньги выданы: отмечен шаг с документом."""
        return any(step.document is not None and step.key in self.done for step in self.chain)

    @property
    def state(self) -> ExecutionState:
        if self.cancelled:
            return ExecutionState.CANCELLED
        return ExecutionState.DONE if self.open_step is None else ExecutionState.OPEN

    def summary(self) -> ExecutionSummary:
        step = self.open_step
        return ExecutionSummary(
            state=self.state,
            step_key=None if step is None else step.key,
            step_title=None if step is None else step.title,
            waiting_since=self.since,
        )


def progress(memo: Memo, rows: Sequence[MemoExecution]) -> Progress | None:
    """Исполнение согласованной записки; не согласована или порядка у неё нет — None."""
    form = memo_form(memo)
    if memo.status is not MemoStatus.APPROVED or form is None or not form.chain:
        return None
    done: dict[str, MemoExecution] = {}
    numbers: dict[str, str | None] = {}
    since = memo.decided_at
    cancelled = False
    for row in rows:
        kind = ExecutionKind(row.kind)
        if kind is ExecutionKind.CORRECTED:
            numbers[row.step_key] = document_number(row)
            continue
        if kind is ExecutionKind.CANCELLED:
            cancelled = True
            continue
        since = row.marked_at
        if kind is ExecutionKind.DONE:
            done[row.step_key], numbers[row.step_key] = row, document_number(row)
        else:
            done.pop(row.step_key, None)
            numbers.pop(row.step_key, None)
    waiting = None if cancelled else next((s for s in form.chain if s.key not in done), None)
    in_order = [row.seq for row in rows] == list(range(1, len(rows) + 1))
    return Progress(
        chain=form.chain,
        rows=rows,
        open_step=waiting,
        since=since if waiting is not None else None,
        intact=in_order and memo.execution_step == (None if waiting is None else waiting.key),
        done=done,
        numbers=numbers,
        cancelled=cancelled,
    )


def first_step(memo: Memo) -> str | None:
    """Шаг, который открывает последняя подпись; порядка с исполнением у записки нет — None."""
    form = memo_form(memo)
    return form.chain[0].key if form is not None and form.chain else None


def mark_parts(
    step_key: str, kind: ExecutionKind, number: str | None, reason: str | None, seq: int
) -> tuple[str, ...]:
    """Что подтверждает отметка сверх содержимого записки; порядок читает проверка архива."""
    return (step_key, kind.value, number or "", reason or "", str(seq))


def row_parts(row: MemoExecution) -> tuple[str, ...]:
    return mark_parts(
        row.step_key, ExecutionKind(row.kind), document_number(row), mark_reason(row), row.seq
    )


def row_subject(memo: Memo, memo_hash: str, row: MemoExecution) -> ConfirmationSubject:
    """Что подтвердила отметка: саму себя, а снятая вместе с мероприятием — его изменение, если эта
    отметка в нём названа. Не названа — предмет её собственный, и запечатанный с ним не сойдётся."""
    own = subject(memo, ACTION_DONE, memo_hash, *row_parts(row))
    event = mark_event(row)
    if event is None or MarkEvent.line(own) not in event.parts:
        return own
    return event.subject(row.tenant_id)


def _seal(row: MemoExecution, column: str, value: str | None) -> bytes | None:
    if value is None:
        return None
    return seal_row(row.tenant_id, MemoExecution.__tablename__, row.id, column, value)


def _open(row: MemoExecution, column: str, blob: bytes | None) -> str | None:
    if blob is None:
        return None
    return open_row(row.tenant_id, MemoExecution.__tablename__, row.id, column, blob)


def seal_mark(
    row: MemoExecution,
    number: str | None,
    reason: str | None,
    proof: ConfirmationProof,
    confirmed: ConfirmationSubject,
    event: MarkEvent | None = None,
) -> None:
    """Номер, причина и доказательство с подтверждённым предметом — в строку: у отметки паролем
    доказательство к содержимому не привязано, правку в базе выдаёт предмет под ключом (sec#35).
    `event` — изменение мероприятия, вместе с которым записку сняли (`confirmed` — его предмет)."""
    row.number_ciphertext = _seal(row, "number_ciphertext", number)
    row.reason_ciphertext = _seal(row, "reason_ciphertext", reason)
    payload = {**proof.model_dump(mode="json"), SEALED_SUBJECT: confirmed.model_dump(mode="json")}
    if event is not None:
        payload[_SEALED_EVENT] = event.model_dump(mode="json")
    row.proof_ciphertext = seal_row(
        row.tenant_id,
        MemoExecution.__tablename__,
        row.id,
        "proof_ciphertext",
        json.dumps(payload, ensure_ascii=False),
    )


def document_number(row: MemoExecution) -> str | None:
    return _open(row, "number_ciphertext", row.number_ciphertext)


def mark_reason(row: MemoExecution) -> str | None:
    return _open(row, "reason_ciphertext", row.reason_ciphertext)


def _payload(row: MemoExecution) -> str:
    return open_row(
        row.tenant_id, MemoExecution.__tablename__, row.id, "proof_ciphertext", row.proof_ciphertext
    )


def mark_proof(row: MemoExecution) -> ConfirmationProof:
    return ConfirmationProof.model_validate_json(_payload(row))


def mark_sealed_subject(row: MemoExecution) -> ConfirmationSubject:
    return ConfirmationSubject.model_validate(json.loads(_payload(row))[SEALED_SUBJECT])


def mark_event(row: MemoExecution) -> MarkEvent | None:
    """Изменение мероприятия, которым записку сняли с исполнения; снял человек шага — None."""
    stored = json.loads(_payload(row)).get(_SEALED_EVENT)
    return None if stored is None else MarkEvent.model_validate(stored)
