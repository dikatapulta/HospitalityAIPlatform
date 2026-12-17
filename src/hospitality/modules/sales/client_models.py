"""ORM-модели клиентов отдела продаж (spec 0098 §3): клиент, контактное лицо, условия договора,
реквизиты для счёта.

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0106 (копия канона 0002). Клиент общий для обоих отделов: у компании
бывают и группа, и банкет. ПД — строки PII_REGISTRY: контактное лицо, частный заказчик,
«Что помнить» (шифртекст, канон `platform/field_encryption.py`).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import (
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

CLIENTS_TABLE: Final = "sales_clients"
REMEMBER_COLUMN: Final = "remember_ciphertext"


class ClientKind(enum.StrEnum):
    """Вид клиента: компания, турагентство, частный заказчик (его имя — ПД)."""

    COMPANY = "company"
    AGENCY = "agency"
    PRIVATE = "private"


client_kind_column_type = Enum(
    ClientKind,
    name="sales_client_kind",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)


class SalesClient(Base):
    """Клиент: компания, агентство или частный заказчик.

    Сегмент и источник — ключи из списков отеля (`TenantConfig.sales`), а не текст: отчёт
    по ним не расползается от опечаток. Ответственный менеджер — id сотрудника; учётку не
    удаляют (ADR-008), поэтому FK без каскада.
    """

    __tablename__ = CLIENTS_TABLE
    __table_args__ = (CheckConstraint("bin_iin ~ '^[0-9]{12}$'", name="bin_iin_digits"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    kind: Mapped[ClientKind] = mapped_column(client_kind_column_type)
    name: Mapped[str] = mapped_column(String(255))
    bin_iin: Mapped[str | None] = mapped_column(String(12))
    segment_key: Mapped[str | None] = mapped_column(String(32))
    source_key: Mapped[str | None] = mapped_column(String(32))
    manager_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # «Что помнить» — шифртекст: привычки и пожелания людей клиента бывают личными.
    remember_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    # Частный заказчик обезличен проходом сроков или стиранием (spec 0108 §5, миграция 0115).
    anonymized_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class SalesContact(Base):
    """Контактное лицо клиента — ПД (PII_REGISTRY); в логи не пишется."""

    __tablename__ = "sales_contacts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="CASCADE"), index=True
    )
    full_name: Mapped[str] = mapped_column(String(255))
    position: Mapped[str | None] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(254))
    language: Mapped[str | None] = mapped_column(String(2))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class SalesAgreement(Base):
    """Условия договора с клиентом на период: тарифы по типам номеров, условия, комиссия.

    Тарифы — JSONB-список `{"room_type", "rate"}` (сумма строкой, без потери копеек): договор
    читается целиком, отдельная таблица ради поиска по типу номера не нужна. Тариф отсюда —
    подсказка брони (§5); счёт и оплата живут в 1С. Файл договора — следующим PR.
    """

    __tablename__ = "sales_agreements"
    __table_args__ = (
        CheckConstraint("valid_to >= valid_from", name="valid_to_after_valid_from"),
        CheckConstraint("commission_percent BETWEEN 0 AND 100", name="commission_percent_range"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[str] = mapped_column(String(64))
    valid_from: Mapped[date] = mapped_column(Date())
    valid_to: Mapped[date] = mapped_column(Date())
    rates: Mapped[list[dict[str, Any]]] = mapped_column(JSONB(), default=list)
    included: Mapped[str | None] = mapped_column(String(500))
    payment_terms: Mapped[str | None] = mapped_column(String(500))
    cancellation_terms: Mapped[str | None] = mapped_column(String(500))
    commission_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class SalesClientRequisites(Base):
    """Реквизиты клиента для счёта (§3, spec 0100 §5): юридический адрес, ИИК, БИК, банк —
    одни на клиента, к проживанию не привязаны (у банкета его нет). «Проверено бухгалтером» —
    кто и когда; правка любого поля проверку снимает. Код контрагента в 1С ставит
    «Связать с контрагентом 1С» (#1520). У частного заказчика ИИК — ПД (PII_REGISTRY)."""

    __tablename__ = "sales_client_requisites"
    __table_args__ = (UniqueConstraint("client_id", name="uq_sales_client_requisites_client_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sales_clients.id", ondelete="CASCADE"))
    legal_address: Mapped[str] = mapped_column(String(500))
    iik: Mapped[str] = mapped_column(String(34))
    bik: Mapped[str] = mapped_column(String(11))
    bank_name: Mapped[str] = mapped_column(String(255))
    onec_counterparty_code: Mapped[str | None] = mapped_column(String(64))
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    verified_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)
    updated_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
