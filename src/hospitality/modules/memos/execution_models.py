"""ORM-модель отметок исполнения записки (spec 0117 §5, §7, ADR-038, #1883).

Тенантная таблица — канон RLS `TenantIsolationCanary` (`platform/models.py`), RLS-блок — в
миграции 0161 (копия канона 0002). Номер документа, причина и доказательство — шифртекст канона
`platform/field_encryption.py` (формат — `execution_state.py`). Строки уходят каскадом вместе с
записью — сроком записки (spec 0077 §8).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, Integer, LargeBinary, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.memos.models import tenant_column
from hospitality.shared.db import Base, UTCDateTime, utc_now


class ExecutionKind(enum.StrEnum):
    """Вид отметки: каждая — своя строка, прежние не меняются."""

    DONE = "done"  # «Исполнено»
    CORRECTED = "corrected"  # «Исправить номер»
    REOPENED = "reopened"  # «Снять отметку»: шаг снова открыт
    CANCELLED = "cancelled"  # «Снять с исполнения»: денег не выдадут, необратимо


class MemoExecution(Base):
    """Отметка исполнения: шаг, вид, номер документа, причина, кто и чем подтвердил, снимок имени
    и должности (как у `MemoSignature`).

    Только вставка: нынешнее состояние — свёртка строк по `seq` (`execution_state.py`). `seq` —
    1, 2, … внутри записки без пропусков и входит в подтверждаемое: удалённую в базе строку видно
    на карточке и в архиве."""

    __tablename__ = "memo_executions"
    __table_args__ = (UniqueConstraint("memo_id", "seq", name="uq_memo_executions_memo_id_seq"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("memos.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer())
    step_key: Mapped[str] = mapped_column(String(40))  # ключ шага цепочки из снимка записки
    # VARCHAR, а не Enum-тип: значения — `ExecutionKind`.
    kind: Mapped[str] = mapped_column(String(16))
    number_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    reason_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    # `passkey` | `password` — `staff_confirm.ConfirmationMethod`.
    method: Mapped[str] = mapped_column(String(16))
    proof_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    signer_name: Mapped[str] = mapped_column(String(255))
    signer_job_title: Mapped[str | None] = mapped_column(String(120))
    marked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
