"""Шифртексты строк модуля memos ↔ значения, хэш содержимого, предмет подтверждения.

Все `*_ciphertext` — через канон `platform/field_encryption.py` с AAD
`{tenant_id}/{таблица}/{id строки}/{колонка}`: шифртекст, переложенный в чужую
строку, не расшифруется. Здесь — единственное место, где модуль знает формат
шифруемых значений и состав подтверждаемого (spec 0077 §4); строки редакций записки и цепочка
их хэшей — `editions.py` (spec 0095 §5) поверх `seal_row`.
"""

from __future__ import annotations

import enum
import json
import uuid
from collections.abc import Iterable, Sequence
from datetime import date
from typing import TYPE_CHECKING, Final, Literal

from pydantic import TypeAdapter

from hospitality.modules.memos.attachment_schemas import MemoAttachmentRead
from hospitality.modules.memos.deposit_schemas import DepositRecord
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoArchiveExport,
    MemoAttachment,
    MemoDemand,
    MemoQuestion,
    MemoSignature,
    MemoSignatureSample,
)
from hospitality.modules.memos.schemas import SignatureDrawing
from hospitality.modules.memos.selection_schemas import ArchiveSelection
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationSubject,
    content_sha256,
)

if TYPE_CHECKING:
    from hospitality.modules.memos.route import Stop

# Действия под подтверждением — `ConfirmationSubject.action`.
ACTION_SEND: Final = "memo_send"
ACTION_SIGN: Final = "memo_sign"
ACTION_RETURN: Final = "memo_return"  # «На переделку» (§3.4, #1278)
ACTION_REJECT: Final = "memo_reject"  # «Отказ»
ACTION_RECEIVE: Final = "memo_demand_receive"  # «Получил(а)» требование объяснения (§6.2)
ACTION_ARCHIVE: Final = "memo_archive"  # скачать архив месяца или выгрузку (spec 0088 §3)
ACTION_ACKNOWLEDGE: Final = "memo_acknowledge"  # «Ознакомлен(а)» (§13.4)
# Шаблон «Возврат депозита» (spec 0095 §4): решение ГМ и «Принять к исполнению».
ACTION_DECIDE: Final = "memo_decide"
ACTION_EXECUTE: Final = "memo_execute"
# «Сохранить редакцию» и «Сдать доработку» (spec 0095 §5): новая редакция под подтверждением.
ACTION_REVISE: Final = "memo_revise"
# Утверждающий подтвердил редакцию, внесённую после его подписи (spec 0095 §5.2).
ACTION_APPROVE_REVISION: Final = "memo_approve_revision"
# Отметки исполнения (spec 0117 §5): «Исполнено», исправление номера и снятия — вид в частях.
ACTION_DONE: Final = "memo_done"
# «Утвердить» версию стандарта банкета (spec 0117 §6): запись — версия, а не записка.
ACTION_STANDARD: Final = "memo_standard_approve"
# «Изменить мероприятие» и «Отменить мероприятие» (spec 0117 §6): запись — мероприятие, одно
# подтверждение на все его записки (`banquet_changing.py`).
ACTION_BANQUET_CHANGE: Final = "memo_banquet_change"
ACTION_BANQUET_CANCEL: Final = "memo_banquet_cancel"


class _Stored(enum.Enum):
    """Поля «Возврата депозита» и способ с порядком — из самой записи (`*_ciphertext`)."""

    STORED = enum.auto()


# Форма записки: своя у отправки (она её сейчас запишет), у остальных — из записи.
StoredForm = MemoForm | None | Literal[_Stored.STORED]
STORED: Final = _Stored.STORED


def _seal(tenant_id: uuid.UUID, table: str, row_id: uuid.UUID, column: str, value: str) -> bytes:
    return encrypt_field(value, field_aad(tenant_id, table, row_id, column))


def _open(tenant_id: uuid.UUID, table: str, row_id: uuid.UUID, column: str, blob: bytes) -> str:
    return decrypt_field(blob, field_aad(tenant_id, table, row_id, column))


def seal_row(tenant_id: uuid.UUID, table: str, row_id: uuid.UUID, column: str, value: str) -> bytes:
    """Шифртекст колонки строки другой таблицы модуля — тем же AAD (`editions.py`)."""
    return _seal(tenant_id, table, row_id, column, value)


def open_row(tenant_id: uuid.UUID, table: str, row_id: uuid.UUID, column: str, blob: bytes) -> str:
    return _open(tenant_id, table, row_id, column, blob)


def seal_memo(memo: Memo, column: str, value: str) -> bytes:
    return _seal(memo.tenant_id, Memo.__tablename__, memo.id, column, value)


def open_memo(memo: Memo, column: str, blob: bytes) -> str:
    return _open(memo.tenant_id, Memo.__tablename__, memo.id, column, blob)


def memo_title(memo: Memo) -> str:
    return open_memo(memo, "title_ciphertext", memo.title_ciphertext)


def memo_body(memo: Memo) -> str:
    return open_memo(memo, "body_ciphertext", memo.body_ciphertext)


def seal_deposit(memo: Memo, record: DepositRecord) -> bytes:
    return seal_memo(memo, "deposit_ciphertext", record.model_dump_json())


def memo_deposit(memo: Memo) -> DepositRecord | None:
    """Поля и расчёт «Возврата депозита» (spec 0095 §3); у других записок — None."""
    blob = memo.deposit_ciphertext
    if blob is None:
        return None
    return DepositRecord.model_validate_json(open_memo(memo, "deposit_ciphertext", blob))


def seal_form(memo: Memo, form: MemoForm) -> bytes:
    return seal_memo(memo, "form_ciphertext", form.model_dump_json())


def memo_form(memo: Memo) -> MemoForm | None:
    """Способ оплаты и снимок порядка (spec 0117 §4); у записок без порядка — None."""
    blob = memo.form_ciphertext
    if blob is None:
        return None
    return MemoForm.model_validate_json(open_memo(memo, "form_ciphertext", blob))


def stored_content_hash(memo: Memo) -> str | None:
    blob = memo.content_hash_ciphertext
    return None if blob is None else open_memo(memo, "content_hash_ciphertext", blob)


def content_parts(
    memo: Memo,
    route: Iterable[Stop],
    acks: Iterable[uuid.UUID] = (),
    *,
    attachments: Sequence[MemoAttachmentRead] = (),
    deposit: DepositRecord | None | Literal[_Stored.STORED] = _Stored.STORED,
    form: StoredForm = _Stored.STORED,
    body: str | None = None,
    title: str | None = None,
) -> list[str]:
    """Неизменное после отправки (§3.2), по порядку: вид, шаблон, заголовок, текст, адресат
    (у записки — пусто), «взамен», маршрут — «этап:id» по этапу, затем id, список «На
    ознакомление» — «ack:id» по id (§13.2). Номера нет — он выдаётся самой отправкой.
    Требование объяснения — только у объяснительной по требованию (у неё маршрута,
    ознакомления и вложений нет — части не путаются). Вложения (§5.2) — только у записки,
    последними, по части на файл в порядке «Приложений»: `attachment:<SHA-256>:<имя>`,
    сумма — от байтов, прочитанных из хранилища (`attachments.read_attachments`). У записки
    без ознакомления и вложений частей `ack:` и `attachment:` нет — её прежние
    доказательства сходятся как были. Поля и расчёт «Возврата депозита» (spec 0095 §5) — части
    `deposit:` в самом конце; у других записок их нет. `deposit` по умолчанию — из записи;
    отправка передаёт расчёт, который она сама запишет. `title`, `body`, `deposit` и вложения
    редакции 2… (spec 0095 §5) передаёт `editions.py`; её части `revision:` и `previous:` идут
    после этих.
    Порядок записки (spec 0117 §4, §6) — части `route:`, `form:` (у банкета — мероприятие и расчёт)
    и `execute:` тоже в самом конце; у остальных записок и у отправленных до порядков их нет, их
    хэш прежний.

    Порядок и состав — ещё и формат архива: их читает проверка без программы
    (`staff_portal/memos_archive_verify.py`, spec 0088 §4.1)."""
    demand = () if memo.demand_id is None else (f"demand:{memo.demand_id}",)
    record = memo_deposit(memo) if deposit is _Stored.STORED else deposit
    payment = memo_form(memo) if form is _Stored.STORED else form
    return [
        memo.kind.value,
        memo.template_key or "",
        memo_title(memo) if title is None else title,
        memo_body(memo) if body is None else body,
        str(memo.addressee_id or ""),
        str(memo.based_on_id or ""),
        *(f"{stop.stage}:{stop.user_id}" for stop in sorted(route)),
        *(f"ack:{user_id}" for user_id in sorted(acks)),
        *demand,
        *(
            f"attachment:{item.sha256}:{item.name}"
            for item in sorted(attachments, key=lambda item: item.position)
        ),
        *(record.parts() if record is not None else ()),
        *(payment.parts() if payment is not None else ()),
    ]


def content_hash(
    memo: Memo,
    route: Iterable[Stop],
    acks: Iterable[uuid.UUID] = (),
    *,
    attachments: Sequence[MemoAttachmentRead] = (),
    deposit: DepositRecord | None | Literal[_Stored.STORED] = _Stored.STORED,
) -> str:
    """SHA-256 неизменного после отправки — `content_parts`."""
    parts = content_parts(memo, route, acks, attachments=attachments, deposit=deposit)
    return content_sha256(*parts)


def seal_attachment_name(row: MemoAttachment, name: str) -> bytes:
    return _seal(row.tenant_id, MemoAttachment.__tablename__, row.id, "name_ciphertext", name)


def attachment_name(row: MemoAttachment) -> str:
    return _open(
        row.tenant_id, MemoAttachment.__tablename__, row.id, "name_ciphertext", row.name_ciphertext
    )


def subject(memo: Memo, action: str, memo_hash: str, *extra: str) -> ConfirmationSubject:
    """Что подтверждается: у «на переделку» и отказа — ещё комментарий (§4)."""
    return ConfirmationSubject(
        tenant_id=memo.tenant_id,
        record_id=memo.id,
        action=action,
        content_sha256=content_sha256(memo_hash, *extra) if extra else memo_hash,
    )


def demand_subject(demand: MemoDemand) -> ConfirmationSubject:
    """Что подтверждает «Получил(а)»: это требование — кто, у кого, какое фото, когда."""
    return ConfirmationSubject(
        tenant_id=demand.tenant_id,
        record_id=demand.id,
        action=ACTION_RECEIVE,
        content_sha256=content_sha256(
            str(demand.demanded_by_id),
            str(demand.employee_id),
            str(demand.file_id),
            demand.created_at.isoformat(),
        ),
    )


def archive_subject(tenant_id: uuid.UUID, month: date) -> ConfirmationSubject:
    """Что подтверждает скачивание архива (spec 0088 §3): отель и месяц. Своей записи
    у архива нет — её место занимает отель."""
    return ConfirmationSubject(
        tenant_id=tenant_id,
        record_id=tenant_id,
        action=ACTION_ARCHIVE,
        content_sha256=content_sha256(month.isoformat()),
    )


def selection_subject(tenant_id: uuid.UUID, selection: ArchiveSelection) -> ConfirmationSubject:
    """Что подтверждает выгрузка за период (spec 0088 §3.1): отель, даты и отбор. Первая
    часть «selection» — подтверждение месяца выгрузку не откроет, и наоборот."""
    return ConfirmationSubject(
        tenant_id=tenant_id,
        record_id=tenant_id,
        action=ACTION_ARCHIVE,
        content_sha256=content_sha256(
            "selection",
            selection.start.isoformat(),
            selection.end.isoformat(),
            selection.service_key or "",
            selection.template_key or "",
            selection.status or "",
        ),
    )


def export_subject(row: MemoArchiveExport) -> ConfirmationSubject:
    """Подтверждаемое строки журнала выгрузок: месяц или отбор (§5)."""
    if row.selection is None:
        return archive_subject(row.tenant_id, row.month)
    return selection_subject(row.tenant_id, ArchiveSelection.model_validate(row.selection))


def seal_export_proof(row: MemoArchiveExport, proof: ConfirmationProof) -> bytes:
    return _seal(
        row.tenant_id,
        MemoArchiveExport.__tablename__,
        row.id,
        "proof_ciphertext",
        proof.model_dump_json(),
    )


def export_proof(row: MemoArchiveExport) -> ConfirmationProof:
    raw = _open(
        row.tenant_id,
        MemoArchiveExport.__tablename__,
        row.id,
        "proof_ciphertext",
        row.proof_ciphertext,
    )
    return ConfirmationProof.model_validate_json(raw)


def seal_receipt(demand: MemoDemand, proof: ConfirmationProof) -> bytes:
    return _seal(
        demand.tenant_id,
        MemoDemand.__tablename__,
        demand.id,
        "received_proof_ciphertext",
        proof.model_dump_json(),
    )


def receipt(demand: MemoDemand) -> ConfirmationProof | None:
    blob = demand.received_proof_ciphertext
    if blob is None:
        return None
    raw = _open(
        demand.tenant_id, MemoDemand.__tablename__, demand.id, "received_proof_ciphertext", blob
    )
    return ConfirmationProof.model_validate_json(raw)


def seal_signature(row: MemoSignature, column: str, value: str) -> bytes:
    return _seal(row.tenant_id, MemoSignature.__tablename__, row.id, column, value)


def comment(row: MemoSignature) -> str | None:
    """Комментарий «на переделку» и отказа — колонка `remark_ciphertext` (имя прежнего хода)."""
    blob = row.remark_ciphertext
    if blob is None:
        return None
    return _open(row.tenant_id, MemoSignature.__tablename__, row.id, "remark_ciphertext", blob)


def seal_question(row: MemoQuestion, column: str, value: str) -> bytes:
    return _seal(row.tenant_id, MemoQuestion.__tablename__, row.id, column, value)


def question_text(row: MemoQuestion) -> str:
    return _open(
        row.tenant_id,
        MemoQuestion.__tablename__,
        row.id,
        "question_ciphertext",
        row.question_ciphertext,
    )


def answer_text(row: MemoQuestion) -> str | None:
    blob = row.answer_ciphertext
    if blob is None:
        return None
    return _open(row.tenant_id, MemoQuestion.__tablename__, row.id, "answer_ciphertext", blob)


# Ключ предмета подтверждения рядом с полями доказательства в шифртексте строки листа.
SEALED_SUBJECT: Final = "memo_subject"


def seal_proof(
    row: MemoSignature, proof: ConfirmationProof, confirmed: ConfirmationSubject
) -> bytes:
    """Доказательство и предмет, который им подтверждён (sec#35). У подписи паролем
    доказательство к действию и тексту не привязано, и ответ строки (подписал, на
    переделку, отказ) правился бы в базе незаметно; предмет под ключом шифрования поля
    такую правку выдаёт. Поля доказательства — прежние: архив и `ConfirmationProof`
    лишний ключ не читают."""
    payload = {**proof.model_dump(mode="json"), SEALED_SUBJECT: confirmed.model_dump(mode="json")}
    return seal_signature(row, "proof_ciphertext", json.dumps(payload, ensure_ascii=False))


def _proof_payload(row: MemoSignature) -> str | None:
    blob = row.proof_ciphertext
    if blob is None:
        return None
    return _open(row.tenant_id, MemoSignature.__tablename__, row.id, "proof_ciphertext", blob)


def proof(row: MemoSignature) -> ConfirmationProof | None:
    raw = _proof_payload(row)
    return None if raw is None else ConfirmationProof.model_validate_json(raw)


def sealed_subject(row: MemoSignature) -> ConfirmationSubject | None:
    """Предмет, запечатанный с доказательством; у строк до sec#35 его нет — None."""
    raw = _proof_payload(row)
    found = None if raw is None else json.loads(raw).get(SEALED_SUBJECT)
    return None if found is None else ConfirmationSubject.model_validate(found)


def seal_ack_proof(row: MemoAcknowledgement, proof: ConfirmationProof) -> bytes:
    return _seal(
        row.tenant_id,
        MemoAcknowledgement.__tablename__,
        row.id,
        "proof_ciphertext",
        proof.model_dump_json(),
    )


def ack_proof(row: MemoAcknowledgement) -> ConfirmationProof | None:
    blob = row.proof_ciphertext
    if blob is None:
        return None
    raw = _open(row.tenant_id, MemoAcknowledgement.__tablename__, row.id, "proof_ciphertext", blob)
    return ConfirmationProof.model_validate_json(raw)


# Образец лежит одним шифртекстом, вид различают поля: `strokes` — штрихи, `png` — снимок (§4.1).
# Колонка и её имя в AAD — прежние: образцы, нарисованные до снимков, читаются без переделки.
_DRAWING: Final[TypeAdapter[SignatureDrawing]] = TypeAdapter(SignatureDrawing)


def seal_drawing(row: MemoSignatureSample, drawing: SignatureDrawing) -> bytes:
    return _seal(
        row.tenant_id,
        MemoSignatureSample.__tablename__,
        row.id,
        "strokes_ciphertext",
        drawing.model_dump_json(),
    )


def drawing(row: MemoSignatureSample) -> SignatureDrawing:
    raw = _open(
        row.tenant_id,
        MemoSignatureSample.__tablename__,
        row.id,
        "strokes_ciphertext",
        row.strokes_ciphertext,
    )
    return _DRAWING.validate_json(raw)
