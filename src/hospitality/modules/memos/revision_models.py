"""ORM-модели редакций записки и её доработки (spec 0095 §5, §7, #1397, #1957).

Четыре тенантные таблицы — канон RLS `TenantIsolationCanary` (`platform/models.py`), RLS-блок — в
миграциях 0099 и 0170 (копия канона 0002), цепочка доработки — 0100. Заголовок, текст, поля, хэш,
«Что исправить», доказательства и примечания — шифртекст канона `platform/field_encryption.py`
(формат — `editions.py`, `approvals.py`). Строки уходят каскадом вместе с записью — сроком записки
(§8 spec 0077).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    ForeignKey,
    LargeBinary,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.memos.models import tenant_column
from hospitality.shared.db import Base, UTCDateTime, utc_now


class MemoRevision(Base):
    """Редакция записки после отправки (spec 0095 §5): номер 2…, текст, у «Возврата депозита» —
    поля с расчётом на её момент (у остальных NULL), хэш (цепочкой к предыдущей), кто правил и по
    чьему поручению, «Что исправить», подтверждение правившего и снимок его имени с должностью.
    `title_ciphertext` и `attachment_ids` (вложения по порядку «Приложений») — NULL, если те же,
    что в предыдущей редакции (§5.2, #1957).

    Редакция 1 — сама запись (`memos`); подписи несут номер своей редакции
    (`memo_signatures.revision`). Строка не меняется: новая правка — новая строка."""

    __tablename__ = "memo_revisions"
    __table_args__ = (
        UniqueConstraint("memo_id", "number", name="uq_memo_revisions_memo_id_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int] = mapped_column(SmallInteger())
    title_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    body_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    attachment_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(Uuid()))
    deposit_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    content_hash_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    editor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    assigned_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    note_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    # `passkey` | `password` — `staff_confirm.ConfirmationMethod`.
    method: Mapped[str] = mapped_column(String(16))
    proof_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    editor_name: Mapped[str] = mapped_column(String(255))
    editor_job_title: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MemoRevisionAssignee(Base):
    """Исполнитель доработки в цепочке (spec 0095 §5): кому, кем и когда поручена, его очередь
    (`position`, с 1) и своё «Что исправить» шифртекстом. `done_at` — когда он передал дальше
    или сдал, `revision` — какую редакцию; `done_at` без `revision` — его пропустил поручивший.
    Открытое поручение — `closed_at` NULL; сдача последним, «Забрать» и отзыв закрывают всю
    цепочку. Строка остаётся: исполнитель видит запись с поручения и после него. У поручений до
    цепочки (миграция 0100) `note_ciphertext` пуст, а сами они закрыты."""

    __tablename__ = "memo_revision_assignees"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    assigned_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    assigned_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    position: Mapped[int] = mapped_column(SmallInteger(), server_default=text("1"))
    note_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    done_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision: Mapped[int | None] = mapped_column(SmallInteger())


class MemoRevisionNote(Base):
    """Примечание к доработке (spec 0095 §5): пишут поручивший и исполнители, пока записка
    в `revising`. Не подпись — без подтверждения; в подписываемое, печать и архив не входит,
    как вопрос (#1280); живёт сроком записки."""

    __tablename__ = "memo_revision_notes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    note_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class MemoRevisionApproval(Base):
    """Подтверждение новой редакции тем, кто записку утверждает (spec 0095 §5.2, #1957): он
    подписал раньше, а записку после него изменили. Строку заводит редакция; пока он не
    подтвердил, `revision` сдвигает следующая редакция. Без подтверждения записка не
    закрывается. Подтверждённую строку база не меняет и не удаляет (миграция 0170)."""

    __tablename__ = "memo_revision_approvals"
    __table_args__ = (
        UniqueConstraint(
            "memo_id", "user_id", "revision", name="uq_memo_revision_approvals_memo_id_user_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memos.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    revision: Mapped[int] = mapped_column(SmallInteger())
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # `passkey` | `password` — `staff_confirm.ConfirmationMethod`; NULL — ещё не подтвердил.
    method: Mapped[str | None] = mapped_column(String(16))
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    signed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    signer_name: Mapped[str | None] = mapped_column(String(255))
    signer_job_title: Mapped[str | None] = mapped_column(String(120))
