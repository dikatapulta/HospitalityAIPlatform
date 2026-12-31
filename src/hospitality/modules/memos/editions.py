"""Редакции записки (spec 0095 §5, #1397, #1957): цепочка хэшей и шифртексты строк.

Редакция 1 — сама запись: текст и поля в `memos`, хэш — `codec.content_parts`, как у любой
записки (у записок без редакций ничего не меняется). Редакция k ≥ 2 — строка `memo_revisions`:
части `codec.content_parts` с её заголовком, текстом, полями и вложениями, затем `revision:<k>` и
`previous:<хэш редакции k − 1>`. Хэш предыдущей считается из данных, а не берётся из строки:
подмена прежней редакции в базе ломает и подписи последующих. Подпись проверяется по своей редакции
(`memo_signatures.revision`): подпись редакции 1 сходится с редакцией 1, а не с последней.

Вложения редакции (§5.2) — список id её строки по порядку «Приложений»; NULL у вложений и
заголовка — как в предыдущей. Убранный файл остаётся строкой `memo_attachments` и частью прежней
редакции: сумма его байтов считается каждый раз, и подмена ломает её подписи.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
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
    memo_title,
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
    """Редакция: номер, заголовок, текст, поля с расчётом, вложения на своих местах, подписываемые
    части и их хэш. `row` — строка `memo_revisions`; у редакции 1 — None."""

    number: int
    title: str
    body: str
    deposit: DepositRecord | None
    attachments: tuple[MemoAttachmentRead, ...]
    parts: tuple[str, ...]
    hash: str
    row: MemoRevision | None = None


@dataclass(frozen=True)
class Frame:
    """Общее у всех редакций: маршрут, ознакомляемые и файлы записки — все, с какой бы редакции
    ни были (`attachments.memo_attachments`): какие из них чьи «Приложения», знает редакция.
    `form` — порядок денежной записки (spec 0117 §4): по умолчанию из записи, отправка передаёт
    собранный ею."""

    route: Sequence[Stop]
    acks: Sequence[uuid.UUID]
    attachments: Sequence[MemoAttachmentRead]
    form: StoredForm = STORED


def placed(files: Iterable[MemoAttachmentRead]) -> tuple[MemoAttachmentRead, ...]:
    """Файлы в порядке «Приложений» — с местами своей редакции: 1, 2, … без пропусков."""
    return tuple(
        item.model_copy(update={"position": place}) for place, item in enumerate(files, start=1)
    )


def first_edition(memo: Memo, frame: Frame, deposit: DepositRecord | None) -> Edition:
    files = tuple(
        sorted(
            (item for item in frame.attachments if item.revision == 1),
            key=lambda item: item.position,
        )
    )
    parts = content_parts(
        memo, frame.route, frame.acks, attachments=files, deposit=deposit, form=frame.form
    )
    return Edition(
        1, memo_title(memo), memo_body(memo), deposit, files, tuple(parts), content_sha256(*parts)
    )


def next_edition(
    memo: Memo,
    frame: Frame,
    previous: Edition,
    body: str,
    deposit: DepositRecord | None,
    *,
    title: str | None = None,
    attachments: tuple[MemoAttachmentRead, ...] | None = None,
    number: int | None = None,
    row: MemoRevision | None = None,
) -> Edition:
    """Редакция после `previous`; без `title` и `attachments` — те же, что в ней; `number` —
    номер из строки (по умолчанию следующий)."""
    number = previous.number + 1 if number is None else number
    title = previous.title if title is None else title
    files = previous.attachments if attachments is None else attachments
    parts = (
        *content_parts(
            memo,
            frame.route,
            frame.acks,
            attachments=files,
            deposit=deposit,
            body=body,
            title=title,
        ),
        f"{REVISION_PREFIX}{number}",
        f"{PREVIOUS_PREFIX}{previous.hash}",
    )
    return Edition(number, title, body, deposit, files, parts, content_sha256(*parts), row)


def editions(
    memo: Memo, frame: Frame, rows: Iterable[MemoRevision], *, first: Edition | None = None
) -> list[Edition]:
    """Все редакции по номеру; `first` — редакция 1, если её поля не из записи (отправка
    передаёт расчёт, который запишет). Пропуск номера в базе (строку удалили) сдвигает
    `previous:` — подписи и подтверждения последующих не сходятся. Строки файла, названного
    редакцией, в базе нет — её «Приложения» без него: хэш тоже не сойдётся."""
    pool = {item.id: item for item in frame.attachments}
    chain = [first or first_edition(memo, frame, memo_deposit(memo))]
    for row in sorted(rows, key=lambda item: item.number):
        chain.append(
            next_edition(
                memo,
                frame,
                chain[-1],
                revision_body(row),
                revision_deposit(row),
                title=revision_title(row),
                attachments=_files(row, pool),
                number=row.number,
                row=row,
            )
        )
    return chain


def _files(
    row: MemoRevision, pool: Mapping[uuid.UUID, MemoAttachmentRead]
) -> tuple[MemoAttachmentRead, ...] | None:
    if row.attachment_ids is None:
        return None
    return placed(pool[file_id] for file_id in row.attachment_ids if file_id in pool)


def attachment_order(
    first: Iterable[uuid.UUID], rows: Iterable[MemoRevision]
) -> dict[int, list[uuid.UUID]]:
    """Id вложений каждой редакции по порядку — без чтения файлов; `first` — у редакции 1."""
    order = {1: list(first)}
    for row in sorted(rows, key=lambda item: item.number):
        same = order[max(order)]
        order[row.number] = same if row.attachment_ids is None else list(row.attachment_ids)
    return order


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


async def latest_titles(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """Заголовок последней редакции записок, где его меняли (§5.2); у остальных — как в записи."""
    found: dict[uuid.UUID, str] = {}
    for memo_id, rows in (await revision_rows(session, memo_ids)).items():
        for row in rows:
            title = revision_title(row)
            if title is not None:
                found[memo_id] = title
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
    row: MemoRevision,
    edition: Edition,
    previous: Edition,
    note: str | None,
    proof: ConfirmationProof,
) -> None:
    """Заголовок, текст, поля, хэш, «Что исправить» и доказательство — шифртекстами в строку.
    Заголовок и вложения те же, что в `previous`, — NULL."""
    row.title_ciphertext = (
        None if edition.title == previous.title else _seal(row, "title_ciphertext", edition.title)
    )
    files = [item.id for item in edition.attachments]
    same_files = files == [item.id for item in previous.attachments]
    row.attachment_ids = None if same_files else files
    row.body_ciphertext = _seal(row, "body_ciphertext", edition.body)
    row.deposit_ciphertext = (
        None
        if edition.deposit is None
        else _seal(row, "deposit_ciphertext", edition.deposit.model_dump_json())
    )
    row.content_hash_ciphertext = _seal(row, "content_hash_ciphertext", edition.hash)
    row.note_ciphertext = None if note is None else _seal(row, "note_ciphertext", note)
    row.proof_ciphertext = _seal(row, "proof_ciphertext", proof.model_dump_json())


def revision_body(row: MemoRevision) -> str:
    return _open(row, "body_ciphertext", row.body_ciphertext)


def revision_title(row: MemoRevision) -> str | None:
    """Заголовок редакции; None — как в предыдущей."""
    blob = row.title_ciphertext
    return None if blob is None else _open(row, "title_ciphertext", blob)


def revision_deposit(row: MemoRevision) -> DepositRecord | None:
    """Поля «Возврата депозита» с расчётом редакции; у других записок — None."""
    blob = row.deposit_ciphertext
    if blob is None:
        return None
    return DepositRecord.model_validate_json(_open(row, "deposit_ciphertext", blob))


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
