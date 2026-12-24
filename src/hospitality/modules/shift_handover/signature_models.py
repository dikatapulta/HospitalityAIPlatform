"""ORM-модель подписи передачи смены (spec 0103 §3, §6; #1564): только вставка.

Подпись принадлежит замороженной редакции: сторона (`out` — сдал, `in` — принял), подписант,
снимок его имени и должности, способ подтверждения, доказательство `platform/staff_confirm`
и замечание принимающего — шифртекстом канона `platform/field_encryption.py` (имя работника
рядом с суммами кассы, PII_REGISTRY). `content_sha256` — хэш подписанного: у сдающего — хэш
редакции, у принимающего — хэш редакции вместе с замечанием (`signing.signed_sha`).
`session_user_id` — в чьей сессии поставлена: в своей сессии (#1564) это сам подписант,
подтверждение коллеги на общем экране (#1565) запишет владельца сессии стойки.

Правку подписи, вставку под незамороженную редакцию и удаление, кроме каскада от удаления
отеля, отвергает триггер миграции 0141. Канон RLS — `TenantIsolationCanary`.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import Enum, ForeignKey, LargeBinary, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class SignatureSide(enum.StrEnum):
    """Сторона подписи: «Смену сдали» и «Смену приняли»."""

    OUT = "out"
    IN = "in"


class SignatureMethod(enum.StrEnum):
    """Чем подтверждена подпись: ключом устройства или паролем кабинета (ADR-008 §8)."""

    PASSKEY = "passkey"
    PASSWORD = "password"  # noqa: S105 — способ подтверждения, не пароль


def _string_enum(enum_class: type[enum.StrEnum], name: str) -> Enum:
    # Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda members: [member.value for member in members],
    )


class HandoverSignature(Base):
    """Подпись редакции передачи; один человек — одна подпись под редакцией."""

    __tablename__ = "handover_signatures"
    __table_args__ = (
        UniqueConstraint(
            "revision_id", "signer_user_id", name="uq_handover_signatures_revision_id_signer"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("handover_revisions.id", ondelete="CASCADE"), index=True
    )
    side: Mapped[SignatureSide] = mapped_column(
        _string_enum(SignatureSide, "handover_signature_side")
    )
    signer_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    # JSON {"name": …, "job_title": …} на момент подписи.
    signer_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    method: Mapped[SignatureMethod] = mapped_column(
        _string_enum(SignatureMethod, "handover_signature_method")
    )
    proof_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    remark_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    content_sha256: Mapped[str] = mapped_column(String(64))
    session_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    signed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
