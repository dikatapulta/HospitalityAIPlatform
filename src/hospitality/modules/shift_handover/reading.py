"""Чтение передачи: тексты редакции, строки, посчитанные ячейки и хэш содержимого.

Тексты редакции — примечание и имена «Смену сдал/принял» — один шифртекст JSON (канон
`platform/field_encryption.py`, AAD строки редакции). Хэш (`content_sha256`) — SHA-256
канонического JSON всего подписываемого: отель, передача, смена, номер и вид редакции,
тексты, строки и итог проверок, у подтянутой из Opera — ещё бизнес-дата и время отчёта
(`platform/staff_confirm.content_sha256`, P-12).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.shift_handover.blank import SIGNERS_PER_SIDE, field_name
from hospitality.modules.shift_handover.calc import compute
from hospitality.modules.shift_handover.errors import not_found
from hospitality.modules.shift_handover.models import (
    HandoverLine,
    HandoverRevision,
    LineOrigin,
    LineSource,
    SheetKind,
    ShiftHandover,
)
from hospitality.modules.shift_handover.schemas import BlankRead, HandoverRead, RevisionRead
from hospitality.modules.shift_handover.signature_reading import roster_read
from hospitality.modules.shift_handover.signature_schemas import SignatureRead
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.platform.staff_confirm import content_sha256

_TEXTS = "texts_ciphertext"
_EMPTY_SIDE = ("",) * SIGNERS_PER_SIDE


@dataclass(frozen=True)
class Texts:
    note: str = ""
    out: tuple[str, ...] = _EMPTY_SIDE
    into: tuple[str, ...] = _EMPTY_SIDE

    def with_signer(self, side: str, index: int, name: str) -> Texts:
        names = list(self.out if side == "out" else self.into)
        names[index] = name
        if side == "out":
            return replace(self, out=tuple(names))
        return replace(self, into=tuple(names))


def aad(revision: HandoverRevision, column: str) -> str:
    return field_aad(revision.tenant_id, HandoverRevision.__tablename__, revision.id, column)


def texts_of(revision: HandoverRevision) -> Texts:
    if revision.texts_ciphertext is None:
        return Texts()
    data = json.loads(decrypt_field(revision.texts_ciphertext, aad(revision, _TEXTS)))
    return Texts(note=data["note"], out=tuple(data["out"]), into=tuple(data["in"]))


def store_texts(revision: HandoverRevision, texts: Texts) -> None:
    if texts == Texts():
        revision.texts_ciphertext = None
        return
    data = {"note": texts.note, "out": list(texts.out), "in": list(texts.into)}
    revision.texts_ciphertext = encrypt_field(
        json.dumps(data, ensure_ascii=False), aad(revision, _TEXTS)
    )


async def lines_of(session: AsyncSession, revision_id: uuid.UUID) -> list[HandoverLine]:
    # populate_existing: строки правятся upsert'ом мимо identity map.
    found = await session.scalars(
        select(HandoverLine)
        .where(HandoverLine.revision_id == revision_id)
        .order_by(HandoverLine.source, HandoverLine.key)
        .execution_options(populate_existing=True)
    )
    return list(found)


async def latest_revision(session: AsyncSession, handover_id: uuid.UUID) -> HandoverRevision:
    revision = await session.scalar(
        select(HandoverRevision)
        .where(HandoverRevision.handover_id == handover_id)
        .order_by(HandoverRevision.number.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if revision is None:
        raise not_found()
    return revision


def line_value(line: HandoverLine) -> Decimal:
    """Значение строки для расчёта: сумма, а у номинала — количество купюр."""
    if line.quantity is not None:
        return Decimal(line.quantity)
    assert line.amount is not None  # ck_handover_lines_has_amount_or_quantity
    return line.amount


def blank_of(config: ShiftHandoverConfig, lines: Sequence[HandoverLine]) -> BlankRead:
    """Банки и номиналы бланка: настройка отеля, а у замороженной строки — ещё и те, что
    отель с тех пор убрал из настройки (в конце, в порядке строк)."""
    banks = list(config.banks)
    notes = set(config.denominations)
    for line in lines:
        if line.source in (LineSource.PMS, LineSource.TERMINAL) and line.key not in banks:
            banks.append(line.key)
        if line.source is LineSource.COUNT and line.key.isdigit():
            notes.add(int(line.key))
    return BlankRead(
        banks=tuple(banks),
        denominations=tuple(sorted(notes, reverse=True)),
        currency=config.currency,
        fiscal_cash_line=config.fiscal_cash_line,
    )


def revision_read(
    revision: HandoverRevision, lines: Sequence[HandoverLine], blank: BlankRead
) -> RevisionRead:
    texts = texts_of(revision)
    reason = revision.correction_reason_ciphertext
    return RevisionRead(
        number=revision.number,
        kind=revision.kind,
        note=texts.note,
        signers_out=texts.out,
        signers_in=texts.into,
        values={
            field_name(line.source, line.key): (
                line.quantity if line.quantity is not None else line_value(line)
            )
            for line in lines
        },
        numbers=compute(
            revision.kind,
            {(line.source, line.key): line_value(line) for line in lines},
            banks=blank.banks,
            denominations=blank.denominations,
        ),
        frozen_at=revision.frozen_at,
        content_sha256=revision.content_sha256,
        correction_reason=(
            decrypt_field(reason, aad(revision, "correction_reason_ciphertext"))
            if reason is not None
            else None
        ),
        after_close=revision.after_close,
        roster=roster_read(revision),
        pms_business_date=revision.pms_business_date,
        pms_taken_at=revision.pms_taken_at,
        pms_report_fields=tuple(
            field_name(line.source, line.key)
            for line in lines
            if line.origin is LineOrigin.PMS_REPORT
        ),
    )


def handover_read(
    handover: ShiftHandover,
    revision: HandoverRevision,
    lines: Sequence[HandoverLine],
    config: ShiftHandoverConfig,
    signed: tuple[int, tuple[SignatureRead, ...]] | None = None,
) -> HandoverRead:
    blank = blank_of(config, lines)
    label = next((shift.label for shift in config.shifts if shift.key == handover.shift_key), "")
    return HandoverRead(
        id=handover.id,
        shift_date=handover.shift_date,
        shift_key=handover.shift_key,
        shift_label=label or handover.shift_key,
        status=handover.status,
        blank=blank,
        revision=revision_read(revision, lines, blank),
        closed_at=handover.closed_at,
        closed_by_user_id=handover.closed_by_user_id,
        trial=config.trial,
        signed_revision=signed[0] if signed is not None else None,
        signatures=signed[1] if signed is not None else (),
        pms_payments=bool(config.pms_payment_codes),
    )


def _money(value: Decimal | None) -> str | None:
    return f"{value:.2f}" if value is not None else None


def content_digest(
    handover: ShiftHandover,
    revision: HandoverRevision,
    kind: SheetKind,
    texts: Texts,
    lines: Sequence[HandoverLine],
    tails: Sequence[Sequence[str | None]] = (),
) -> str:
    """Хэш подписываемого содержимого редакции; суммы — с двумя знаками, строки — по ключу.
    Хвосты (`tail_snapshot.py`) входят, только когда они есть: хэш прежних редакций тот же."""
    content: dict[str, object] = {
        "tenant": str(handover.tenant_id),
        "handover": str(handover.id),
        "shift_date": handover.shift_date.isoformat(),
        "shift_key": handover.shift_key,
        "revision": revision.number,
        "kind": kind.value,
        "note": texts.note,
        "out": list(texts.out),
        "in": list(texts.into),
        "lines": sorted(
            [
                line.source.value,
                line.key,
                _money(line.amount),
                line.quantity,
                line.currency,
                line.origin.value,
            ]
            for line in lines
        ),
        "card_unexplained": _money(revision.card_unexplained),
        "cash_difference": _money(revision.cash_difference),
    }
    if revision.roster is not None:
        # Состав смены входит в подписываемое (§6, #1564); у редакции без него хэш прежний.
        content["roster"] = revision.roster
    if tails:
        content["tails"] = [list(tail) for tail in tails]
    if revision.pms_taken_at is not None and revision.pms_business_date is not None:
        # Только у подтянутой из Opera: хэш ручных редакций остаётся прежним.
        content["pms_report"] = {
            "business_date": revision.pms_business_date.isoformat(),
            "taken_at": revision.pms_taken_at.isoformat(),
        }
    return content_sha256(
        json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )
