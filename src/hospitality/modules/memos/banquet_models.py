"""ORM-модели банкета (spec 0117 §6–§7, #1897): мероприятие, его записки и стандарты отеля.

Тенантные таблицы — канон RLS `TenantIsolationCanary` (`platform/models.py`), RLS-блок — в
миграции 0162 (копия канона 0002). Название мероприятия и доказательство утверждения — шифртекст
канона `platform/field_encryption.py`. Срок мероприятия — срок его записок: ушла последняя, уходит
и оно (`retention.py`); версии стандарта остаются, пока отель на платформе.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.memos.models import tenant_column
from hospitality.shared.db import Base, UTCDateTime, utc_now


class MemoBanquetStandard(Base):
    """Версия стандарта одного вида банкетной записки: нормы, ставки, доля (`rules` — схема вида,
    `banquet_schemas.py`; деньги и доли — строками).

    Действует последняя утверждённая; прежние версии не правятся и не удаляются. Должность — снимок
    на день утверждения, имени строка не хранит: учётка — `approved_by_id`."""

    __tablename__ = "memo_banquet_standards"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "kind", "version", name="uq_memo_banquet_standards_tenant_id_kind_version"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    # VARCHAR, а не Enum-тип: значения — банкетные виды `MemoRouteKind`.
    kind: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer())
    rules: Mapped[dict[str, Any]] = mapped_column(JSONB())
    proposed_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    proposed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # NULL — ещё не утверждена и в расчёт не идёт.
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    approver_job_title: Mapped[str | None] = mapped_column(String(120))
    # `passkey` | `password` — `staff_confirm.ConfirmationMethod`.
    method: Mapped[str | None] = mapped_column(String(16))
    proof_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())


class MemoBanquet(Base):
    """Мероприятие, которое вводят один раз: из него выходят три записки.

    `starts_at` — начало по поясу отеля, в UTC. `amount` — сумма, от которой считается снабжение, и
    `amount_base` — что это за сумма (стоимость банкета или себестоимость, как велел стандарт в день
    ввода): стандарт стал считать от другого — прежнее число не годится. `version` — версия данных
    мероприятия: «Изменить мероприятие» (PR 4б) заведёт следующую. `sales_event_id` пуст, пока
    нет раздела «Продажи, залы» (spec 0099)."""

    __tablename__ = "memo_banquets"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    title_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    hall: Mapped[str] = mapped_column(String(80))
    guests: Mapped[int] = mapped_column(Integer())
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    amount_base: Mapped[str] = mapped_column(String(16))  # `SupplyBase`
    supply_method: Mapped[str] = mapped_column(String(16))  # `PaymentMethod`
    version: Mapped[int] = mapped_column(SmallInteger(), default=1, server_default=text("1"))
    sales_event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class MemoBanquetMemo(Base):
    """Записка мероприятия: `place` — 1 официанты и посудомойщицы, 2 повара, 3 снабжение.

    На одном месте записок бывает несколько: возвращённую или отозванную заменяет новая «на основе
    этой». Живая из них — одна (`banquet_store.place_holder`)."""

    __tablename__ = "memo_banquet_memos"
    __table_args__ = (UniqueConstraint("memo_id", name="uq_memo_banquet_memos_memo_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    banquet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memo_banquets.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(SmallInteger())  # версия данных мероприятия
    place: Mapped[int] = mapped_column(SmallInteger())
    memo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("memos.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
