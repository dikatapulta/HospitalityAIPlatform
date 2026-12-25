"""ORM-модели модуля shift_handover: передача смены, её редакции и строки кассы (spec 0103 §3).

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0134 (копия канона 0002). Суммы — `NUMERIC(14,2)` и `Decimal`, время —
UTC, дата смены — местная дата её начала по поясу отеля.

Подписанное не меняется (ADR-034 §2): строки замороженной редакции и сама замороженная
редакция неизменяемы не только в коде — триггеры миграции 0134 отвергают их правку и удаление
(каскад от удаления отеля проходит). Примечание и имена сдавших и принявших — шифртекст канона
`platform/field_encryption.py`: имена работников рядом с суммами кассы (PII_REGISTRY).
Сотрудник — FK на `users` без каскада: учётки гасятся, а не удаляются (ADR-008 §1).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

MONEY = Numeric(precision=14, scale=2, asdecimal=True)
MAX_LINE_KEY_CHARS = 32


class HandoverStatus(enum.StrEnum):
    """Путь передачи (§3): `draft` → `frozen` → `closed`; «Исправить» возвращает `frozen`
    в `draft`; `paper` — «передана на бумаге» вместо незакрытой передачи."""

    DRAFT = "draft"
    FROZEN = "frozen"
    CLOSED = "closed"
    PAPER = "paper"


class SheetKind(enum.StrEnum):
    """Вид бланка, как на бумаге (§4): «Сходится» и «Не сходится»."""

    MATCH = "match"
    MISMATCH = "mismatch"


class LineSource(enum.StrEnum):
    """Откуда сумма строки (§3): Opera, терминал банка, X-отчёт кассы, пересчёт, объяснение."""

    PMS = "pms"
    TERMINAL = "terminal"
    FISCAL = "fiscal"
    COUNT = "count"
    ADJUSTMENT = "adjustment"


class LineOrigin(enum.StrEnum):
    """Кто внёс сумму: человек руками или отчёт оплат Opera (шаг 4, #1566)."""

    MANUAL = "manual"
    PMS_REPORT = "pms_report"


def _string_enum(enum_class: type[enum.StrEnum], name: str) -> Enum:
    # Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda members: [member.value for member in members],
    )


def _tenant_column() -> Mapped[uuid.UUID]:
    return mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )


class ShiftHandover(Base):
    """Передача смены — одна на дату начала смены и ключ смены из конфига отеля."""

    __tablename__ = "shift_handovers"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "shift_date", "shift_key", name="uq_shift_handovers_tenant_id_shift"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = _tenant_column()
    shift_date: Mapped[date] = mapped_column(Date())
    shift_key: Mapped[str] = mapped_column(String(16))
    status: Mapped[HandoverStatus] = mapped_column(
        _string_enum(HandoverStatus, "shift_handover_status"), default=HandoverStatus.DRAFT
    )
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # «Подписано на бумаге» или «Передана на бумаге»: кто и когда.
    closed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class HandoverRevision(Base):
    """Редакция передачи: вид бланка, тексты и строки; незамороженная у передачи одна —
    это черновик. Фиксация пишет итог обеих проверок и `content_sha256`, после чего строка
    неизменяема (триггер миграции 0134). `card_unexplained` и `cash_difference` NULL —
    проверки нет у вида бланка или её поля не заполнены."""

    __tablename__ = "handover_revisions"
    __table_args__ = (
        UniqueConstraint("handover_id", "number", name="uq_handover_revisions_handover_id_number"),
        Index(
            "uq_handover_revisions_one_draft",
            "handover_id",
            unique=True,
            postgresql_where=text("frozen_at IS NULL"),
        ),
        CheckConstraint(
            "(frozen_at IS NULL) = (content_sha256 IS NULL)", name="frozen_has_content_sha256"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = _tenant_column()
    handover_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("shift_handovers.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int] = mapped_column(Integer())
    kind: Mapped[SheetKind] = mapped_column(
        _string_enum(SheetKind, "handover_sheet_kind"), default=SheetKind.MATCH
    )
    # JSON {"note": …, "out": […], "in": […]} — примечание и имена «Смену сдал/принял».
    texts_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    frozen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    frozen_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    card_unexplained: Mapped[Decimal | None] = mapped_column(MONEY)
    cash_difference: Mapped[Decimal | None] = mapped_column(MONEY)
    # Исправление: причина шифртекстом; после закрытия — ещё доказательство подтверждения.
    correction_reason_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    after_close: Mapped[bool] = mapped_column(Boolean(), default=False)
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    # Состав смены (§6, #1564): {"out": [id | None, …], "in": […]} по строкам бланка; NULL —
    # подписей в программе у редакции нет. Входит в хэш замороженной редакции (`roster.py`).
    roster: Mapped[dict[str, list[str | None]] | None] = mapped_column(JSONB(none_as_null=True))
    # «Подтянуть из Opera» (§7, миграция 0142): бизнес-дата и время снимка отчёта оплат.
    # Заполнены — вид бланка ставит сервер (ADR-034 §3); пусто — суммы Opera вписаны руками.
    pms_business_date: Mapped[date | None] = mapped_column(Date())
    pms_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class HandoverLine(Base):
    """Строка редакции: источник, ключ (банк, номинал или поле бланка), сумма или количество
    купюр. Строки замороженной редакции не меняются и не удаляются (триггер миграции 0134)."""

    __tablename__ = "handover_lines"
    __table_args__ = (
        UniqueConstraint(
            "revision_id", "source", "key", name="uq_handover_lines_revision_id_source_key"
        ),
        CheckConstraint(
            "amount IS NOT NULL OR quantity IS NOT NULL", name="has_amount_or_quantity"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = _tenant_column()
    revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("handover_revisions.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[LineSource] = mapped_column(_string_enum(LineSource, "handover_line_source"))
    key: Mapped[str] = mapped_column(String(MAX_LINE_KEY_CHARS))
    amount: Mapped[Decimal | None] = mapped_column(MONEY)
    quantity: Mapped[int | None] = mapped_column(Integer())
    currency: Mapped[str] = mapped_column(String(3))
    origin: Mapped[LineOrigin] = mapped_column(
        _string_enum(LineOrigin, "handover_line_origin"), default=LineOrigin.MANUAL
    )
    updated_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
