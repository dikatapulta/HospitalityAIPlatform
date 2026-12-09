"""Сборка доказательств записки для архива месяца (spec 0088 §4.1, #1240).

Подтверждаемое берётся из тех же мест, что проверка листа: содержимое —
`codec.content_parts`, действие строки — `cards.signed_action`. Отдельной записи того,
что подписано, здесь нет: разойтись с `verify_proof` нечему.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping

from hospitality.modules.memos.cards import OpenedCard, proof_key_ids, signed_action
from hospitality.modules.memos.codec import content_parts
from hospitality.modules.memos.evidence_schemas import (
    DeviceEvidence,
    MemoEvidence,
    SignatureEvidence,
)
from hospitality.modules.memos.models import MemoSignature
from hospitality.modules.memos.route import route_of
from hospitality.platform.staff_confirm import ConfirmationProof
from hospitality.platform.staff_passkey_history import PasskeyHistory
from hospitality.platform.staff_passkey_records import PasskeyRecord, passkey_records


async def key_records(cards: Iterable[OpenedCard]) -> dict[uuid.UUID, PasskeyRecord]:
    """Ключи устройств всех листов одним запросом — и погашенные."""
    return await passkey_records(proof_key_ids(stored for card in cards for stored in card.proofs))


def memo_evidence(
    card: OpenedCard,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> MemoEvidence:
    """Доказательства листа записки; порядок строк — как в листе."""
    return MemoEvidence(
        tenant_id=card.memo.tenant_id,
        memo_id=card.memo.id,
        content=tuple(content_parts(card.memo, route_of(card.rows), card.attachments)),
        signatures=tuple(
            _signature(card, row, stored, histories, records)
            for row, stored in zip(card.rows, card.proofs, strict=True)
        ),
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
    action, parts = signed_action(row)
    return SignatureEvidence(
        user_id=row.user_id,
        stage=row.stage,
        action=action,
        parts=parts,
        proof=stored,
        device=_device(row, stored, histories, records),
    )


def _device(
    row: MemoSignature,
    stored: ConfirmationProof,
    histories: Mapping[uuid.UUID, PasskeyHistory],
    records: Mapping[uuid.UUID, PasskeyRecord],
) -> DeviceEvidence | None:
    if stored.passkey_id is None:
        return None
    record = records.get(stored.passkey_id)
    # Ключ чужой учётки подписи не подтверждает — как в `staff_confirm.verify_proof`.
    if record is None or record.user_id != row.user_id:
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
