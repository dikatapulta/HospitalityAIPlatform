"""Сходится ли доказательство и что о ключе и пароле обязан назвать показ (spec 0077 §4) — одно у
строк листов (`cards.py`), отметок исполнения (`execution_read.py`) и выгрузок (`exports.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationSubject,
    verify_proof,
)
from hospitality.platform.staff_passkey_history import PasskeyHistory, passkey_history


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
