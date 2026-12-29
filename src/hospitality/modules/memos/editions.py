"""Редакции записки о возврате депозита (spec 0095 §5, #1397): цепочка хэшей и шифртексты строк.

Редакция 1 — сама запись: текст и поля в `memos`, хэш — `codec.content_parts`, как у любой
записки (у записок без редакций ничего не меняется). Редакция k ≥ 2 — строка `memo_revisions`:
части `codec.content_parts` с её текстом и полями, затем `revision:<k>` и `previous:<хэш редакции
k − 1>`. Хэш предыдущей считается из данных, а не берётся из строки: подмена прежней редакции в
базе ломает и подписи последующих. Подпись проверяется по своей редакции
(`memo_signatures.revision`): подпись редакции 1 сходится с редакцией 1, а не с последней.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.codec import (
    STORED,
    StoredForm,
    content_parts,
    memo_body,
    memo_deposit,
    open_row,
    seal_row,
    stored_content_hash,
)
from hospitality.modules.memos.deposit_schemas import DepositRecord
from hospitality.modules.memos.revision_models import (
    MemoRevision,
    MemoRevisionAssignee,
    MemoRevisionNote,
)
from hospitality.platform.staff_confirm import ConfirmationProof, content_sha256

if TYPE_CHECKING:
    from hospitality.modules.memos.attachment_schemas import MemoAttachmentRead
    from hospitality.modules.memos.models import Memo
    from hospitality.modules.memos.route import Stop

REVISION_PREFIX: Final = "revision:"
PREVIOUS_PREFIX: Final = "previous:"


@dataclass(frozen=True)
class Edition:
    """Редакция: номер, текст, поля с расчётом, подписываемые части и их хэш. `row` — строка
    `memo_revisions`; у редакции 1 — None."""

    number: int
    body: str
    deposit: DepositRecord | None
    parts: tuple[str, ...]
    hash: str
    row: MemoRevision | None = None


@dataclass(frozen=True)
class Frame:
    """Неизменное у всех редакций: маршрут, ознакомляемые и вложения (§5: правятся только
    текст и поля). `form` — порядок денежной записки (spec 0117 §4): по умолчанию из записи,
    отправка передаёт собранный ею."""

    route: Sequence[Stop]
    acks: Sequence[uuid.UUID]
    attachments: Sequence[MemoAttachmentRead]
    form: StoredForm = STORED


def first_edition(memo: Memo, frame: Frame, deposit: DepositRecord | None) -> Edition:
    parts = content_parts(
        memo,
        frame.route,
        frame.acks,
        attachments=frame.attachments,
        deposit=deposit,
        form=frame.form,
    )
    return Edition(1, memo_body(memo), deposit, tuple(parts), content_sha256(*parts))


def next_edition(
    memo: Memo,
    frame: Frame,
    previous: Edition,
    body: str,
    deposit: DepositRecord,
    *,
    number: int | None = None,
    row: MemoRevision | None = None,
) -> Edition:
    """Редакция после `previous`; `number` — номер из строки (по умолчанию следующий)."""
    number = previous.number + 1 if number is None else number
    parts = (
        *content_parts(
            memo, frame.route, frame.acks, attachments=frame.attachments, deposit=deposit, body=body
        ),
        f"{REVISION_PREFIX}{number}",
        f"{PREVIOUS_PREFIX}{previous.hash}",
    )
    return Edition(number, body, deposit, parts, content_sha256(*parts), row)


def editions(
    memo: Memo, frame: Frame, rows: Iterable[MemoRevision], *, first: Edition | None = None
) -> list[Edition]:
    """Все редакции по номеру; `first` — редакция 1, если её поля не из записи (отправка
    передаёт расчёт, который запишет). Пропуск номера в базе (строку удалили) сдвигает
    `previous:` — подписи и подтверждения последующих не сходятся."""
    chain = [first or first_edition(memo, frame, memo_deposit(memo))]
    for row in sorted(rows, key=lambda item: item.number):
        chain.append(
            next_edition(
                memo,
                frame,
                chain[-1],
                revision_body(row),
                revision_deposit(row),
                number=row.number,
                row=row,
            )
        )
    return chain


def edition_of(chain: Sequence[Edition], number: int) -> Edition | None:
    return next((edition for edition in chain if edition.number == number), None)


def chain_intact(memo: Memo, chain: Sequence[Edition]) -> bool:
    """Хэши, записанные отправкой и каждой редакцией, сходятся с данными."""
    stored = stored_content_hash(memo)
    if stored is not None and stored != chain[0].hash:
        return False
    return all(
        edition.row is None or revision_hash(edition.row) == edition.hash for edition in chain
    )


async def revision_rows(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MemoRevision]]:
    """Редакции 2… записок по id — по номеру."""
    found: dict[uuid.UUID, list[MemoRevision]] = {memo_id: [] for memo_id in memo_ids}
    if found:
        for row in await session.scalars(
            select(MemoRevision)
            .where(MemoRevision.memo_id.in_(found))
            .order_by(MemoRevision.number)
        ):
            found[row.memo_id].append(row)
    return found


async def note_rows(session: AsyncSession, memo_id: uuid.UUID) -> list[MemoRevisionNote]:
    """Примечания к доработкам записки — по времени."""
    rows = await session.scalars(
        select(MemoRevisionNote)
        .where(MemoRevisionNote.memo_id == memo_id)
        .order_by(MemoRevisionNote.created_at, MemoRevisionNote.id)
    )
    return list(rows)


def _seal(row: MemoRevision, column: str, value: str) -> bytes:
    return seal_row(row.tenant_id, MemoRevision.__tablename__, row.id, column, value)


def _open(row: MemoRevision, column: str, blob: bytes) -> str:
    return open_row(row.tenant_id, MemoRevision.__tablename__, row.id, column, blob)


def seal_revision(
    row: MemoRevision, edition: Edition, note: str | None, proof: ConfirmationProof
) -> None:
    """Текст, поля, хэш, «Что исправить» и доказательство — шифртекстами в строку."""
    assert edition.deposit is not None  # редакции бывают только у записки о возврате
    row.body_ciphertext = _seal(row, "body_ciphertext", edition.body)
    row.deposit_ciphertext = _seal(row, "deposit_ciphertext", edition.deposit.model_dump_json())
    row.content_hash_ciphertext = _seal(row, "content_hash_ciphertext", edition.hash)
    row.note_ciphertext = None if note is None else _seal(row, "note_ciphertext", note)
    row.proof_ciphertext = _seal(row, "proof_ciphertext", proof.model_dump_json())


def revision_body(row: MemoRevision) -> str:
    return _open(row, "body_ciphertext", row.body_ciphertext)


def revision_deposit(row: MemoRevision) -> DepositRecord:
    return DepositRecord.model_validate_json(
        _open(row, "deposit_ciphertext", row.deposit_ciphertext)
    )


def revision_hash(row: MemoRevision) -> str:
    return _open(row, "content_hash_ciphertext", row.content_hash_ciphertext)


def revision_note(row: MemoRevision) -> str | None:
    blob = row.note_ciphertext
    return None if blob is None else _open(row, "note_ciphertext", blob)


def revision_proof(row: MemoRevision) -> ConfirmationProof:
    return ConfirmationProof.model_validate_json(
        _open(row, "proof_ciphertext", row.proof_ciphertext)
    )


def seal_step_note(row: MemoRevisionAssignee, note: str) -> bytes:
    """«Что исправить» исполнителя цепочки — в его строку."""
    table = MemoRevisionAssignee.__tablename__
    return seal_row(row.tenant_id, table, row.id, "note_ciphertext", note)


def step_note(row: MemoRevisionAssignee) -> str:
    """«Что исправить» исполнителя; у поручения до цепочки (миграция 0100) его нет — пусто."""
    blob = row.note_ciphertext
    table = MemoRevisionAssignee.__tablename__
    return "" if blob is None else open_row(row.tenant_id, table, row.id, "note_ciphertext", blob)


def seal_note(row: MemoRevisionNote, text: str) -> bytes:
    return seal_row(row.tenant_id, MemoRevisionNote.__tablename__, row.id, "note_ciphertext", text)


def note_text(row: MemoRevisionNote) -> str:
    return open_row(
        row.tenant_id,
        MemoRevisionNote.__tablename__,
        row.id,
        "note_ciphertext",
        row.note_ciphertext,
    )
