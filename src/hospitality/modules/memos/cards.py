"""Карточка записи: расшифровка и проверка доказательств листа (spec 0077 §4, §5).

Одна сборка на два чтения: карточка участника (`reading.get_memo`) и файл архива
месяца (`archive.py`, spec 0088 §4) — разойтись в том, что сказано о подписи, они не
могут. Прав здесь нет: кому отдавать, решает вызывающий.

Два шага: `open_card` расшифровывает (внутри транзакции чтения — нечитаемая запись
откатывает и строку просмотра), `signed_card` проверяет каждое доказательство против
нынешнего содержимого (`staff_confirm.verify_proof`, свои платформенные сессии).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import signer_ids
from hospitality.modules.memos.codec import (
    ACTION_DECIDE,
    ACTION_REMARK,
    ACTION_SEND,
    ACTION_SIGN,
    content_hash,
    decision_comment,
    memo_body,
    memo_title,
    proof,
    remark,
    stored_content_hash,
    strokes,
    subject,
)
from hospitality.modules.memos.models import (
    Memo,
    MemoSignature,
    MemoSignatureSample,
    SignatureResponse,
    SignatureRole,
)
from hospitality.modules.memos.schemas import SignatureRead, SignatureSampleRead
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationProof,
    ConfirmationSubject,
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


def summary_fields(memo: Memo, signers: list[uuid.UUID]) -> dict[str, object]:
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
        "signer_ids": signers,
    }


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
            id=sample.id, strokes=strokes(sample), created_at=sample.created_at
        )
        for sample in samples
    }


def open_card(
    memo: Memo,
    rows: list[MemoSignature],
    samples: dict[uuid.UUID, SignatureSampleRead],
    *,
    based_on_number: str | None,
) -> OpenedCard:
    memo_hash = content_hash(memo, signer_ids(rows))
    stored_hash = stored_content_hash(memo)
    intact = stored_hash is None or stored_hash == memo_hash
    if not intact:
        logger.warning("memo_content_changed_after_send", memo_id=str(memo.id))
    return OpenedCard(
        memo=memo,
        rows=rows,
        samples=samples,
        proofs=[proof(row) for row in rows],
        memo_hash=memo_hash,
        fields={
            **summary_fields(memo, signer_ids(rows)),
            "template_key": memo.template_key,
            "body": memo_body(memo),
            "based_on_id": memo.based_on_id,
            "based_on_number": based_on_number,
            "demand_id": memo.demand_id,
            "submitted_at": memo.submitted_at,
            "decided_at": memo.decided_at,
            "withdrawn_at": memo.withdrawn_at,
            "decision_comment": decision_comment(memo),
            "content_intact": intact,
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


async def key_histories(cards: Iterable[OpenedCard]) -> dict[uuid.UUID, PasskeyHistory]:
    """История ключей всех листов одним запросом."""
    return await proof_keys(stored for card in cards for stored in card.proofs)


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
    """Поля карточки с листом подписей; каждое доказательство проверено."""
    signatures = [
        await _signature(card, row, stored, keys)
        for row, stored in zip(card.rows, card.proofs, strict=True)
    ]
    return {**card.fields, "signatures": signatures}


def signed_action(memo: Memo, row: MemoSignature) -> tuple[str, tuple[str, ...]]:
    """Что подтверждала строка — по её роли и ответу (как в `signing._prepare`): действие и
    его текст сверх содержимого записки — замечание; решение и комментарий."""
    if row.role is SignatureRole.AUTHOR:
        return ACTION_SEND, ()
    if row.role is SignatureRole.ADDRESSEE:
        return ACTION_DECIDE, (memo.status.value, decision_comment(memo) or "")
    if row.response is SignatureResponse.REMARK:
        return ACTION_REMARK, (remark(row) or "",)
    return ACTION_SIGN, ()


def _signed_subject(memo: Memo, row: MemoSignature, memo_hash: str) -> ConfirmationSubject:
    action, parts = signed_action(memo, row)
    return subject(memo, action, memo_hash, *parts)


async def _signature(
    card: OpenedCard,
    row: MemoSignature,
    stored: ConfirmationProof | None,
    keys: dict[uuid.UUID, PasskeyHistory],
) -> SignatureRead:
    checked: dict[str, object] = {"proof_status": None}
    if stored is not None:
        confirmed = _signed_subject(card.memo, row, card.memo_hash)
        checked = await proof_fields(confirmed, stored, row.user_id, keys)
    return SignatureRead.model_validate(
        {
            "user_id": row.user_id,
            "role": row.role,
            "response": row.response,
            "remark": remark(row),
            "method": ConfirmationMethod(row.method) if row.method else None,
            "signed_at": row.signed_at,
            "sample": card.samples.get(row.sample_id) if row.sample_id else None,
            **checked,
        }
    )
