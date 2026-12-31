"""Сборка доказательств записки для архива месяца (spec 0088 §4.1, #1240).

Подтверждаемое берётся из тех же мест, что проверка листа: содержимое —
`codec.content_parts`, действие строки — `cards.signed_action`, у отметки ознакомления —
`memo_acknowledge` без частей сверх содержимого (spec 0077 §13.6). Отдельной записи того,
что подписано, здесь нет: разойтись с `verify_proof` нечему. У записки с редакциями (spec 0095
§5–§6) — части каждой редакции 2…, подтверждение правившего (`memo_revise`) и утверждающих,
подписавших раньше (`memo_approve_revision`, §5.2); строка листа несёт номер своей редакции,
отметки ознакомления — последней.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping

from hospitality.modules.memos.cards import (
    OpenedCard,
    card_proofs,
    row_edition,
    signed_action,
)
from hospitality.modules.memos.codec import (
    ACTION_ACKNOWLEDGE,
    ACTION_APPROVE_REVISION,
    ACTION_DONE,
    ACTION_REVISE,
)
from hospitality.modules.memos.editions import Edition, revision_proof
from hospitality.modules.memos.evidence_schemas import (
    DeviceEvidence,
    MemoEvidence,
    RevisionEvidence,
    SignatureEvidence,
)
from hospitality.modules.memos.execution_models import MemoExecution
from hospitality.modules.memos.execution_state import mark_event, row_parts
from hospitality.modules.memos.models import MemoAcknowledgement, MemoSignature
from hospitality.modules.memos.proofs import proof_key_ids
from hospitality.modules.memos.revision_models import MemoRevisionApproval
from hospitality.platform.staff_confirm import ConfirmationProof
from hospitality.platform.staff_passkey_history import PasskeyHistory
from hospitality.platform.staff_passkey_records import PasskeyRecord, passkey_records


async def key_records(cards: Iterable[OpenedCard]) -> dict[uuid.UUID, PasskeyRecord]:
    """Ключи устройств всех листов одним запросом — и погашенные."""
    return await passkey_records(
        proof_key_ids(stored for card in cards for stored in card_proofs(card))
    )


def memo_evidence(
    card: OpenedCard,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> MemoEvidence:
    """Доказательства листов записки; порядок строк — как в листе, ознакомление — по id.
    `content` — части редакции 1, `revisions` — следующих (spec 0095 §6)."""
    latest = card.editions[-1].number
    return MemoEvidence(
        tenant_id=card.memo.tenant_id,
        memo_id=card.memo.id,
        content=card.editions[0].parts,
        signatures=tuple(
            _signature(card, row, stored, histories, records)
            for row, stored in zip(card.rows, card.proofs, strict=True)
        ),
        acknowledgements=tuple(
            _acknowledgement(row, stored, histories, records, latest)
            for row, stored in zip(card.acks, card.ack_proofs, strict=True)
        ),
        revisions=tuple(
            _revision(edition, histories, records)
            for edition in card.editions
            if edition.row is not None
        ),
        approvals=tuple(
            _approval(row, stored, histories, records)
            for row, stored in zip(card.approvals, card.approval_proofs, strict=True)
        ),
        executions=tuple(
            _execution(row, stored, histories, records, latest)
            for row, stored in zip(
                card.executions.rows if card.executions is not None else (),
                card.execution_proofs,
                strict=True,
            )
        ),
    )


def _execution(
    row: MemoExecution,
    stored: ConfirmationProof,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
    revision: int,
) -> SignatureEvidence:
    """Отметка исполнения (spec 0117 §8): сверх содержимого подтверждены шаг, вид, номер, причина
    и место в истории — всё, что о ней говорит лист."""
    return SignatureEvidence(
        user_id=row.user_id,
        revision=revision,
        action=ACTION_DONE,
        parts=row_parts(row),
        proof=stored,
        device=_device(row.user_id, stored, histories, records),
        event=mark_event(row),
    )


def _revision(
    edition: Edition,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> RevisionEvidence:
    """Редакция 2…: её части и подтверждение правившего (`memo_revise`, без частей сверх)."""
    row = edition.row
    assert row is not None  # редакция 1 — сама запись, у неё строки нет
    stored = revision_proof(row)
    return RevisionEvidence(
        number=edition.number,
        content=edition.parts,
        user_id=row.editor_id,
        assigned_by_id=row.assigned_by_id,
        action=ACTION_REVISE,
        proof=stored,
        device=_device(row.editor_id, stored, histories, records),
    )


def _approval(
    row: MemoRevisionApproval,
    stored: ConfirmationProof | None,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> SignatureEvidence:
    """Подтверждение редакции утверждающим; записку закрыли раньше, чем он подтвердил, — без
    доказательства."""
    return SignatureEvidence(
        user_id=row.user_id,
        revision=row.revision,
        action=None if stored is None else ACTION_APPROVE_REVISION,
        parts=(),
        proof=stored,
        device=None if stored is None else _device(row.user_id, stored, histories, records),
    )


def _acknowledgement(
    row: MemoAcknowledgement,
    stored: ConfirmationProof | None,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
    revision: int,
) -> SignatureEvidence:
    if stored is None:
        return SignatureEvidence(
            user_id=row.user_id, action=None, parts=(), proof=None, device=None
        )
    return SignatureEvidence(
        user_id=row.user_id,
        revision=revision,
        action=ACTION_ACKNOWLEDGE,
        parts=(),
        proof=stored,
        device=_device(row.user_id, stored, histories, records),
    )


def _signature(
    card: OpenedCard,
    row: MemoSignature,
    stored: ConfirmationProof | None,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> SignatureEvidence:
    if stored is None:
        return SignatureEvidence(
            user_id=row.user_id, stage=row.stage, action=None, parts=(), proof=None, device=None
        )
    edition = row_edition(card, row)
    action, parts = signed_action(card.memo, card.rows, row, edition.deposit)
    return SignatureEvidence(
        user_id=row.user_id,
        stage=row.stage,
        revision=row.revision,
        action=action,
        parts=parts,
        proof=stored,
        device=_device(row.user_id, stored, histories, records),
    )


def _device(
    user_id: uuid.UUID,
    stored: ConfirmationProof,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> DeviceEvidence | None:
    if stored.passkey_id is None:
        return None
    record = records.get(stored.passkey_id)
    # Ключ чужой учётки подписи не подтверждает — как в `staff_confirm.verify_proof`.
    if record is None or record.user_id != user_id:
        return None
    history = histories.get(stored.passkey_id)
    return DeviceEvidence(
        public_key=record.public_key,
        algorithm=record.algorithm,
        label=record.device_label,
        bound_at=record.bound_at,
        bound_after_reset_at=history.bound_after_reset_at if history else None,
        revoked_at=record.revoked_at,
        revoked_reason=record.revoked_reason,
    )
