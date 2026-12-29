"""ORM-модели денег запроса (spec 0107 §2–§3): поступление и распределение.

Веха оплаты (`models.SalesPayment`) — сколько и к какому сроку должен клиент; **поступление** —
какие деньги обнаружены (рукой, строкой выгрузки 1С, уведомлением платёжного провайдера);
**распределение** — к какой вехе их отнёс человек и кто подтвердил оплату. Отметки «оплачено»
у вехи нет: её состояние считается из подтверждённых распределений (`money.py`).

`allocated_amount` поступления — сумма его распределений: CHECK «не больше суммы поступления»
держит инвариант и при гонке, распределение меняет её под замком строки (`allocations.py`).
Ключ повтора — (отель, источник, внешний идентификатор) у 1С и провайдера: тот же файл и то же
уведомление строк не прибавляют. Таблицы тенантные, RLS — миграция 0116 (копия канона 0002).
Деньги — `Numeric(12, 2)`.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Numeric,
    String,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import enum_type
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class ReceiptDirection(enum.StrEnum):
    """`in` — деньги от клиента, `out` — возврат клиенту (исходящий платёж из 1С)."""

    IN = "in"
    OUT = "out"


class ReceiptSource(enum.StrEnum):
    """Откуда отель узнал о деньгах (spec 0107 §6)."""

    MANUAL = "manual"
    ACCOUNTING = "accounting"
    PROVIDER = "provider"


class ReceiptState(enum.StrEnum):
    """`received` — «Получена информация об оплате»: ждёт, пока человек отнесёт и подтвердит;
    `foreign` — «Не наша оплата»; `duplicate` — «Это то же поступление», что другое: в суммах
    его нет."""

    RECEIVED = "received"
    FOREIGN = "foreign"
    DUPLICATE = "duplicate"


class SalesReceipt(Base):
    """Поступление: направление, источник, дата, сумма, плательщик, назначение платежа.

    `inquiry_id` — запрос, по которому пришли деньги, если он известен сразу (рукой в карточке,
    ссылка провайдера на веху); строка 1С приходит без него — «Без запроса», пока её не отнесли.
    `closed_inquiry` — «Оплата по закрытому запросу»: по ссылке — запрос в любом закрытом статусе,
    иначе — в статусе «Отказ».
    `not_same_receipt_ids` — поступления, про которые человек ответил «Это другое»: их больше
    не предлагают как возможный повтор. Плательщик и назначение у частного лица — ПД.
    """

    __tablename__ = "sales_receipts"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(
            "allocated_amount >= 0 AND allocated_amount <= amount",
            name="allocated_within_amount",
        ),
        CheckConstraint(
            "(state = 'duplicate') = (same_as_receipt_id IS NOT NULL)",
            name="duplicate_has_original",
        ),
        CheckConstraint(
            "(state = 'foreign') = (foreign_reason IS NOT NULL)", name="foreign_has_reason"
        ),
        CheckConstraint(
            "source = 'manual' OR external_id IS NOT NULL", name="external_id_from_source"
        ),
        Index(
            "uq_sales_receipts_external_id",
            "tenant_id",
            "source",
            "external_id",
            unique=True,
            postgresql_where="source <> 'manual'",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="SET NULL"), index=True
    )
    direction: Mapped[ReceiptDirection] = mapped_column(
        enum_type(ReceiptDirection, "sales_receipt_direction")
    )
    source: Mapped[ReceiptSource] = mapped_column(enum_type(ReceiptSource, "sales_receipt_source"))
    state: Mapped[ReceiptState] = mapped_column(
        enum_type(ReceiptState, "sales_receipt_state"), default=ReceiptState.RECEIVED
    )
    received_on: Mapped[date] = mapped_column(Date())
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    allocated_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal(0), server_default=text("0")
    )
    payer_name: Mapped[str | None] = mapped_column(String(255))
    payer_bin_iin: Mapped[str | None] = mapped_column(String(12), index=True)
    purpose: Mapped[str | None] = mapped_column(String(500))
    # 1С — номер документа, провайдер — id платежа, рукой — номер платёжки (без ключа повтора).
    external_id: Mapped[str | None] = mapped_column(String(128))
    same_as_receipt_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sales_receipts.id"))
    not_same_receipt_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid()), default=list, server_default=text("'{}'")
    )
    closed_inquiry: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    # «Не наша оплата» — причина словами сотрудника.
    foreign_reason: Mapped[str | None] = mapped_column(String(500))
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # None — записала программа по снимку 1С или уведомлению провайдера.
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class SalesReceiptAllocation(Base):
    """Распределение: какая часть поступления отнесена к какой вехе, кто отнёс; подтверждение —
    кто, когда, «за кого» (замещение) и доказательство окна `platform/staff_confirm` (JSON).
    Подтверждённое не снимается (ERR-SALES-043): исправление — возвратом или новой записью."""

    __tablename__ = "sales_receipt_allocations"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(
            "(confirmed_at IS NULL) = (confirmed_by_user_id IS NULL)",
            name="confirmed_has_author",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_receipts.id", ondelete="CASCADE"), index=True
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_payments.id", ondelete="CASCADE"), index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    allocated_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    allocated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    proof: Mapped[dict[str, Any] | None] = mapped_column(JSONB())
