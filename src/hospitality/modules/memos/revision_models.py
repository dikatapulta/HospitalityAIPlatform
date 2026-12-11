"""ORM-модели редакций записки о возврате депозита и её доработки (spec 0095 §5, §7, #1397).

Три тенантные таблицы — канон RLS `TenantIsolationCanary` (`platform/models.py`), RLS-блок — в
миграции 0099 (копия канона 0002). Текст, поля, хэш, «Что исправить», доказательство и
примечания — шифртекст канона `platform/field_encryption.py` (формат — `editions.py`). Строки
уходят каскадом вместе с записью — сроком записки (§8 spec 0077).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, LargeBinary, SmallInteger, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.memos.models import tenant_column
from hospitality.shared.db import Base, UTCDateTime, utc_now


class MemoRevision(Base):
    """Редакция записки о возврате депозита после отправки (spec 0095 §5): номер 2…, текст и
    поля с расчётом на её момент, хэш (цепочкой к предыдущей), кто правил и по чьему
    поручению, «Что исправить», подтверждение правившего и снимок его имени с должностью.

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
    body_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    deposit_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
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
    """Исполнитель доработки (spec 0095 §5): кому, кем и когда поручена. Открытое поручение —
    `closed_at` NULL; сдача, «Забрать» и отзыв закрывают его. Строка остаётся: исполнитель
    видит запись с поручения и после него."""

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
