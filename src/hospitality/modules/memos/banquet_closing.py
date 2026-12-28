"""Закрытие версии мероприятия — строка `memo_banquet_changes` (spec 0117 §6–§7, #1902): шифртексты
и что о ней сказать на карточке закрытой записки. Пишет строку `banquet_changing.py`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.banquet_change_schemas import BanquetClosed
from hospitality.modules.memos.banquet_models import (
    BanquetChangeKind,
    MemoBanquetChange,
    MemoBanquetMemo,
)
from hospitality.modules.memos.banquet_schemas import BanquetPlace
from hospitality.modules.memos.banquet_store import banquet_link, closing_change, version_memos
from hospitality.modules.memos.codec import SEALED_SUBJECT, open_row, seal_row
from hospitality.modules.memos.execution_schemas import MarkEvent
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.proofs import proof_fields, proof_keys
from hospitality.platform.memo_routes_config import BANQUET_KINDS
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationProof,
    ConfirmationSubject,
    ProofStatus,
    content_sha256,
)
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_EVENT: Final = "event"


def _seal(row: MemoBanquetChange, column: str, value: str) -> bytes:
    return seal_row(row.tenant_id, MemoBanquetChange.__tablename__, row.id, column, value)


def _open(row: MemoBanquetChange, column: str, blob: bytes) -> str:
    return open_row(row.tenant_id, MemoBanquetChange.__tablename__, row.id, column, blob)


def seal_change(
    row: MemoBanquetChange, reason: str | None, proof: ConfirmationProof, event: MarkEvent
) -> None:
    """Причина и доказательство с подтверждённым — как у отметки исполнения (`seal_mark`)."""
    row.reason_ciphertext = None if reason is None else _seal(row, "reason_ciphertext", reason)
    payload = {
        **proof.model_dump(mode="json"),
        SEALED_SUBJECT: event.subject(row.tenant_id).model_dump(mode="json"),
        _EVENT: event.model_dump(mode="json"),
    }
    row.proof_ciphertext = _seal(row, "proof_ciphertext", json.dumps(payload, ensure_ascii=False))


def change_parts(version: int, *what: str) -> tuple[str, str]:
    """Первые две части подтверждаемого: какую версию закрывают и что сделали — новые данные или
    причина отмены, хэшем: в доказательства соседних записок они не уходят."""
    return str(version), content_sha256(*what)


async def _replacement(
    session: AsyncSession, link: MemoBanquetMemo, change: MemoBanquetChange
) -> BanquetPlace | None:
    if change.kind != BanquetChangeKind.CHANGED.value:
        return None
    memo: Memo | None = (await version_memos(session, link.banquet_id, link.version + 1)).get(
        link.place
    )
    if memo is None:  # черновик удалён по сроку
        return None
    return BanquetPlace(
        kind=BANQUET_KINDS[link.place - 1], memo_id=memo.id, number=memo.number, status=memo.status
    )


async def closing_of(
    session: AsyncSession, staff: StaffContext, memo: Memo
) -> tuple[MemoBanquetChange, BanquetPlace | None] | None:
    """Чем закрыта записка банкета и что на её месте теперь — второе только автору; действует или
    не банкетная — None."""
    link = await banquet_link(session, memo.id)
    change = None if link is None else await closing_change(session, link.banquet_id, link.version)
    if link is None or change is None:
        return None
    mine = memo.author_id == staff.user_id
    return change, await _replacement(session, link, change) if mine else None


async def read_closed(row: MemoBanquetChange, replacement: BanquetPlace | None) -> BanquetClosed:
    """Строка закрытия с проверкой доказательства: версию или причину поправили в базе — `mismatch`
    и у подтверждённого паролем."""
    raw = json.loads(_open(row, "proof_ciphertext", row.proof_ciphertext))
    stored = ConfirmationProof.model_validate(raw)
    sealed = ConfirmationSubject.model_validate(raw[SEALED_SUBJECT])
    event = MarkEvent.model_validate(raw[_EVENT])
    blob = row.reason_ciphertext
    reason = None if blob is None else _open(row, "reason_ciphertext", blob)
    confirmed = event.subject(row.tenant_id)
    checked = await proof_fields(confirmed, stored, row.user_id, await proof_keys([stored]))
    changed_reason = reason is not None and event.parts[:2] != change_parts(row.version, reason)
    if sealed != confirmed or event.parts[0] != str(row.version) or changed_reason:
        logger.warning("memo_banquet_change_changed", banquet_id=str(row.banquet_id))
        checked["proof_status"] = ProofStatus.MISMATCH
    return BanquetClosed.model_validate(
        {
            "kind": BanquetChangeKind(row.kind),
            "changed_at": stored.confirmed_at,
            "signer_name": row.signer_name,
            "signer_job_title": row.signer_job_title,
            "method": ConfirmationMethod(row.method),
            "reason": reason,
            "replacement": replacement,
            **checked,
        }
    )
