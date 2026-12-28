"""Карточка записи: расшифровка и проверка доказательств листа (spec 0077 §4, §5).

Одна сборка на два чтения: карточка участника (`reading.get_memo`) и файл архива
месяца (`archive.py`, spec 0088 §4) — разойтись в том, что сказано о подписи, они не
могут. Прав здесь нет: кому отдавать, решает вызывающий.

Два шага: `open_card` расшифровывает (внутри транзакции чтения — нечитаемая запись
откатывает и строку просмотра), `signed_card` проверяет каждое доказательство листа
подписей и листа ознакомления (§13.5) против нынешнего содержимого
(`staff_confirm.verify_proof`, свои платформенные сессии). У записки о возврате депозита с
редакциями (spec 0095 §5) подпись проверяется по своей редакции, текст и поля карточки —
последней, редакции и подтверждения правивших — списком `revisions`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.ack_schemas import AcknowledgementRead
from hospitality.modules.memos.attachment_schemas import MemoAttachmentRead
from hospitality.modules.memos.codec import (
    ACTION_ACKNOWLEDGE,
    ACTION_REJECT,
    ACTION_RETURN,
    ACTION_REVISE,
    ACTION_SEND,
    ACTION_SIGN,
    ack_proof,
    answer_text,
    comment,
    drawing,
    memo_form,
    memo_title,
    proof,
    question_text,
    sealed_subject,
    subject,
)
from hospitality.modules.memos.deposit import is_deposit, step_action
from hospitality.modules.memos.deposit_schemas import DepositRecord
from hospitality.modules.memos.editions import (
    Edition,
    Frame,
    chain_intact,
    edition_of,
    editions,
    revision_note,
    revision_proof,
)
from hospitality.modules.memos.execution_models import ExecutionKind, MemoExecution
from hospitality.modules.memos.execution_schemas import (
    ExecutionMarkRead,
    ExecutionRead,
    ExecutionStepRead,
)
from hospitality.modules.memos.execution_state import (
    Progress,
    document_number,
    mark_proof,
    mark_reason,
    mark_sealed_subject,
    progress,
    row_subject,
)
from hospitality.modules.memos.executors import StepPeople
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoQuestion,
    MemoSignature,
    MemoSignatureSample,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.revision_models import MemoRevision
from hospitality.modules.memos.revision_schemas import MemoRevisionRead
from hospitality.modules.memos.route import route_of, step_reminded_at, waiting_since
from hospitality.modules.memos.schemas import QuestionRead, SignatureRead, SignatureSampleRead
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationProof,
    ConfirmationSubject,
    ProofStatus,
    verify_proof,
)
from hospitality.platform.staff_passkey_history import PasskeyHistory, passkey_history
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


@dataclass(frozen=True)
class OpenedCard:
    """Расшифрованная запись: поля карточки без листа и то, чем проверяется лист."""

    memo: Memo
    rows: list[MemoSignature]
    samples: dict[uuid.UUID, SignatureSampleRead]
    proofs: list[ConfirmationProof | None]
    memo_hash: str
    fields: dict[str, object]
    acks: list[MemoAcknowledgement]
    ack_proofs: list[ConfirmationProof | None]
    opened: Mapping[uuid.UUID, datetime]
    # Вложения с суммой прочитанных байтов — часть подписанного (§5.2).
    attachments: tuple[MemoAttachmentRead, ...] = ()
    # Редакции по номеру (spec 0095 §5); у записки без редакций — одна, сама запись.
    editions: tuple[Edition, ...] = ()
    revision_proofs: tuple[ConfirmationProof | None, ...] = ()
    # Предмет, запечатанный с доказательством строки листа (sec#35); у старых строк — None.
    sealed_subjects: tuple[ConfirmationSubject | None, ...] = ()
    # Исполнение денежной записки (spec 0117 §5): свёртка отметок, их доказательства и люди
    # шагов по нынешней настройке (в архиве — пусто).
    executions: Progress | None = None
    execution_proofs: tuple[ConfirmationProof, ...] = ()
    executors: StepPeople = field(default_factory=dict)


def summary_fields(
    memo: Memo,
    rows: Iterable[MemoSignature],
    questions: Iterable[MemoQuestion] = (),
    marks: Sequence[MemoExecution] = (),
    *,
    as_executor: bool = False,
) -> dict[str, object]:
    """Строка реестра; «Кому» записки — получатели последнего этапа маршрута (§5.1);
    с какого времени ждёт — по листу и открытому вопросу (§14.1), а исполнителя (`as_executor`) —
    с открытия его шага (spec 0117 §5)."""
    rows = list(rows)
    form = memo_form(memo)
    executing = progress(memo, marks)
    route = route_of(rows)
    last = route[-1].stage if route else None
    return {
        "id": memo.id,
        "kind": memo.kind,
        "number": memo.number,
        "status": memo.status,
        "title": memo_title(memo),
        "author_id": memo.author_id,
        "addressee_id": memo.addressee_id,
        "created_at": memo.created_at,
        "sent_at": memo.sent_at,
        "updated_at": memo.updated_at,
        "current_stage": memo.current_stage,
        "recipient_ids": [stop.user_id for stop in route],
        "final_recipient_ids": [stop.user_id for stop in route if stop.stage == last],
        "waiting_since": (
            executing.since
            if as_executor and executing is not None
            else waiting_since(memo, rows, questions)
        ),
        "template_key": memo.template_key,
        "payment_method": form.method if form is not None else None,
        "route_titles": {step.stage: step.title for step in form.steps} if form is not None else {},
        "execution": executing.summary() if executing is not None else None,
    }


async def load_questions(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MemoQuestion]]:
    """Вопросы и ответы записок по id — по времени вопроса (§3.4)."""
    found: dict[uuid.UUID, list[MemoQuestion]] = {memo_id: [] for memo_id in memo_ids}
    if found:
        for row in await session.scalars(
            select(MemoQuestion)
            .where(MemoQuestion.memo_id.in_(found))
            .order_by(MemoQuestion.asked_at, MemoQuestion.id)
        ):
            found[row.memo_id].append(row)
    return found


def read_questions(questions: Iterable[MemoQuestion]) -> list[QuestionRead]:
    return [
        QuestionRead(
            asked_by_id=row.asked_by_id,
            question=question_text(row),
            asked_at=row.asked_at,
            answer=answer_text(row),
            answered_at=row.answered_at,
        )
        for row in questions
    ]


async def signature_samples(
    session: AsyncSession, rows: Iterable[MemoSignature]
) -> dict[uuid.UUID, SignatureSampleRead]:
    """Образцы подписи листа по id — и погашенные: лист ссылается на бывший при подписи."""
    ids = {row.sample_id for row in rows if row.sample_id is not None}
    if not ids:
        return {}
    samples = await session.scalars(
        select(MemoSignatureSample).where(MemoSignatureSample.id.in_(ids))
    )
    return {
        sample.id: SignatureSampleRead(
            id=sample.id, drawing=drawing(sample), created_at=sample.created_at
        )
        for sample in samples
    }


def open_card(
    memo: Memo,
    rows: list[MemoSignature],
    samples: dict[uuid.UUID, SignatureSampleRead],
    *,
    based_on_number: str | None,
    questions: Iterable[MemoQuestion] = (),
    attachments: Sequence[MemoAttachmentRead] = (),
    acks: Iterable[MemoAcknowledgement] = (),
    opened: Mapping[uuid.UUID, datetime] | None = None,
    revisions: Sequence[MemoRevision] = (),
    executions: Sequence[MemoExecution] = (),
    executors: StepPeople | None = None,
) -> OpenedCard:
    """`acks` — лист ознакомления по id сотрудника; `opened` — первое открытие записки
    каждым (журнал просмотров) — «открыл, не отметил» (§13.5); в архиве его нет. Вложения
    читает вызывающий (`attachments.read_attachments`) — сумма от байтов хранилища, а сборка
    карточки остаётся без ввода-вывода. `revisions` — редакции 2… (`editions.revision_rows`),
    `executions` — отметки исполнения (`execution_state.execution_rows`)."""
    questions = list(questions)
    ack_list = list(acks)
    frame = Frame(route_of(rows), [row.user_id for row in ack_list], attachments)
    chain = editions(memo, frame, revisions)
    latest = chain[-1]
    intact = chain_intact(memo, chain)
    if not intact:
        logger.warning("memo_content_changed_after_send", memo_id=str(memo.id))
    executing = progress(memo, executions)
    if executing is not None and not executing.intact:
        logger.warning("memo_execution_history_changed", memo_id=str(memo.id))
    return OpenedCard(
        memo=memo,
        rows=rows,
        samples=samples,
        proofs=[proof(row) for row in rows],
        sealed_subjects=tuple(sealed_subject(row) for row in rows),
        acks=ack_list,
        ack_proofs=[ack_proof(row) for row in ack_list],
        opened=opened or {},
        memo_hash=latest.hash,
        attachments=tuple(attachments),
        editions=tuple(chain),
        revision_proofs=tuple(
            revision_proof(edition.row) if edition.row is not None else None for edition in chain
        ),
        executions=executing,
        execution_proofs=tuple(mark_proof(row) for row in executing.rows) if executing else (),
        executors=executors or {},
        fields={
            **summary_fields(memo, rows, questions, executions),
            "body": latest.body,
            "based_on_id": memo.based_on_id,
            "based_on_number": based_on_number,
            "demand_id": memo.demand_id,
            "submitted_at": memo.submitted_at,
            "decided_at": memo.decided_at,
            "withdrawn_at": memo.withdrawn_at,
            "questions": read_questions(questions),
            "attachments": list(attachments),
            "attachments_count": len(attachments),
            "monetary": memo.monetary,
            "content_intact": intact,
            "ack_service_keys": list(memo.ack_service_keys),
            "ack_user_ids": list(memo.ack_user_ids),
            "ack_reminded_at": memo.ack_reminded_at,
            "reminded_at": step_reminded_at(
                memo, rows, questions, executing.since if executing is not None else None
            ),
            "deposit": latest.deposit,
            "revision": latest.number,
        },
    )


def proof_key_ids(proofs: Iterable[ConfirmationProof | None]) -> set[uuid.UUID]:
    return {
        stored.passkey_id
        for stored in proofs
        if stored is not None and stored.passkey_id is not None
    }


async def proof_keys(
    proofs: Iterable[ConfirmationProof | None],
) -> dict[uuid.UUID, PasskeyHistory]:
    """История ключей этих доказательств одним запросом."""
    return await passkey_history(proof_key_ids(proofs))


def card_proofs(card: OpenedCard) -> list[ConfirmationProof | None]:
    """Доказательства обоих листов записки, подтверждения редакций и отметок исполнения."""
    return [*card.proofs, *card.ack_proofs, *card.revision_proofs, *card.execution_proofs]


async def key_histories(cards: Iterable[OpenedCard]) -> dict[uuid.UUID, PasskeyHistory]:
    """История ключей всех листов одним запросом."""
    return await proof_keys(stored for card in cards for stored in card_proofs(card))


async def proof_fields(
    confirmed: ConfirmationSubject,
    stored: ConfirmationProof,
    signer_user_id: uuid.UUID,
    keys: dict[uuid.UUID, PasskeyHistory],
) -> dict[str, object]:
    """Сходится ли доказательство и что о пароле и ключе обязан назвать показ (§4) — одно
    у строки листа подписей и у выгрузки архива (spec 0088 §5)."""
    key = keys.get(stored.passkey_id) if stored.passkey_id else None
    return {
        "proof_status": await verify_proof(confirmed, stored, signer_user_id=signer_user_id),
        "password_reset_at": stored.password_reset_at,
        "key_reset_revoked_at": key.reset_revoked_at if key else None,
        "key_bound_after_reset_at": key.bound_after_reset_at if key else None,
    }


async def signed_card(card: OpenedCard, keys: dict[uuid.UUID, PasskeyHistory]) -> dict[str, object]:
    """Поля карточки с листами подписей и ознакомления; каждое доказательство проверено."""
    signatures = [
        await _signature(card, row, stored, sealed, keys)
        for row, stored, sealed in zip(card.rows, card.proofs, card.sealed_subjects, strict=True)
    ]
    acknowledgements = [
        await _acknowledgement(card, row, stored, keys)
        for row, stored in zip(card.acks, card.ack_proofs, strict=True)
    ]
    revisions = (
        [
            await _revision(card, edition, stored, keys)
            for edition, stored in zip(card.editions, card.revision_proofs, strict=True)
        ]
        if len(card.editions) > 1
        else []
    )
    return {
        **card.fields,
        "signatures": signatures,
        "acknowledgements": acknowledgements,
        "revisions": revisions,
        "execution": await _execution(card, keys),
    }


async def _execution(
    card: OpenedCard, keys: dict[uuid.UUID, PasskeyHistory]
) -> ExecutionRead | None:
    """Ход исполнения (spec 0117 §5): шаги с действующими отметками и вся история; каждая отметка
    проверена против нынешнего содержимого, как строка листа, время — из доказательства."""
    state = card.executions
    if state is None:
        return None
    history: list[ExecutionMarkRead] = []
    for row, stored in zip(state.rows, card.execution_proofs, strict=True):
        confirmed = row_subject(card.memo, card.memo_hash, row)
        checked = await proof_fields(confirmed, stored, row.user_id, keys)
        if mark_sealed_subject(row) != confirmed:
            logger.warning("memo_execution_subject_changed", memo_id=str(card.memo.id))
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
                executor_ids=list(card.executors.get(step.key, ())),
            )
        )
    return ExecutionRead(
        **state.summary().model_dump(), steps=steps, history=history, intact=state.intact
    )


async def _revision(
    card: OpenedCard,
    edition: Edition,
    stored: ConfirmationProof | None,
    keys: dict[uuid.UUID, PasskeyHistory],
) -> MemoRevisionRead:
    """Редакция с подтверждением правившего (spec 0095 §5); редакция 1 — отправка автора."""
    row = edition.row
    if row is None:
        return MemoRevisionRead(
            number=edition.number,
            body=edition.body,
            deposit=edition.deposit,
            editor_id=card.memo.author_id,
            edited_at=card.memo.sent_at,
            proof_status=None,
        )
    checked: dict[str, object] = {"proof_status": None}
    if stored is not None:
        confirmed = subject(card.memo, ACTION_REVISE, edition.hash)
        checked = await proof_fields(confirmed, stored, row.editor_id, keys)
    return MemoRevisionRead.model_validate(
        {
            "number": edition.number,
            "body": edition.body,
            "deposit": edition.deposit,
            "editor_id": row.editor_id,
            "assigned_by_id": row.assigned_by_id,
            "note": revision_note(row),
            "edited_at": row.created_at,
            "method": ConfirmationMethod(row.method),
            "editor_name": row.editor_name,
            "editor_job_title": row.editor_job_title,
            **checked,
        }
    )


async def _acknowledgement(
    card: OpenedCard,
    row: MemoAcknowledgement,
    stored: ConfirmationProof | None,
    keys: dict[uuid.UUID, PasskeyHistory],
) -> AcknowledgementRead:
    checked: dict[str, object] = {"proof_status": None}
    if stored is not None:
        confirmed = subject(card.memo, ACTION_ACKNOWLEDGE, card.memo_hash)
        checked = await proof_fields(confirmed, stored, row.user_id, keys)
    return AcknowledgementRead.model_validate(
        {
            "user_id": row.user_id,
            "acknowledged_at": row.acknowledged_at,
            "method": ConfirmationMethod(row.method) if row.method else None,
            "opened_at": card.opened.get(row.user_id),
            "signer_name": row.signer_name,
            "signer_job_title": row.signer_job_title,
            **checked,
        }
    )


def row_edition(card: OpenedCard, row: MemoSignature) -> Edition:
    """Редакция, которую подтвердила строка (spec 0095 §5). Номера нет в цепочке (строку
    редакции удалили в базе) — пустая редакция: доказательство ключом не сойдётся."""
    found = edition_of(card.editions, row.revision)
    return found or Edition(row.revision, "", None, (), "")


def signed_action(
    memo: Memo, rows: Sequence[MemoSignature], row: MemoSignature, deposit: DepositRecord | None
) -> tuple[str, tuple[str, ...]]:
    """Что подтверждала строка — по её роли и ответу (как в `signing._prepare`): действие и
    его текст сверх содержимого записки — комментарий «на переделку» и отказа; у записки о
    возврате депозита — решение ГМ на шагах «Решение» и «На исполнение» (spec 0095 §4) по полям
    редакции строки (`deposit`)."""
    if row.role is SignatureRole.AUTHOR:
        return ACTION_SEND, ()
    if row.response is SignatureResponse.RETURNED:
        return ACTION_RETURN, (comment(row) or "",)
    if row.response is SignatureResponse.REJECTED:
        return ACTION_REJECT, (comment(row) or "",)
    record = deposit if is_deposit(memo) else None
    stepped = step_action(rows, row, record) if record is not None else None
    return stepped or (ACTION_SIGN, ())


def _signed_subject(card: OpenedCard, row: MemoSignature) -> ConfirmationSubject:
    edition = row_edition(card, row)
    action, parts = signed_action(card.memo, card.rows, row, edition.deposit)
    return subject(card.memo, action, edition.hash, *parts)


async def _signature(
    card: OpenedCard,
    row: MemoSignature,
    stored: ConfirmationProof | None,
    sealed: ConfirmationSubject | None,
    keys: dict[uuid.UUID, PasskeyHistory],
) -> SignatureRead:
    """Строка листа. Подтверждённое не то, что строка говорит сейчас (ответ, запись,
    содержимое правили в базе), — `mismatch` и у подписи паролем (sec#35). Время — из
    доказательства под ключом шифрования, а не из открытой колонки `signed_at`."""
    checked: dict[str, object] = {"proof_status": None}
    if stored is not None:
        confirmed = _signed_subject(card, row)
        checked = await proof_fields(confirmed, stored, row.user_id, keys)
        if sealed is not None and sealed != confirmed:
            logger.warning("memo_signature_subject_changed", memo_id=str(card.memo.id))
            checked["proof_status"] = ProofStatus.MISMATCH
    return SignatureRead.model_validate(
        {
            "user_id": row.user_id,
            "role": row.role,
            "stage": row.stage,
            "response": row.response,
            "comment": comment(row),
            "method": ConfirmationMethod(row.method) if row.method else None,
            "signed_at": stored.confirmed_at if stored is not None else row.signed_at,
            "sample": card.samples.get(row.sample_id) if row.sample_id else None,
            "signer_name": row.signer_name,
            "signer_job_title": row.signer_job_title,
            "decision": row.decision,
            "revision": row.revision,
            **checked,
        }
    )
