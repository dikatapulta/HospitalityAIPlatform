"""ORM-модели модуля budgets: подразделения, статьи, журнал лимитов, закупки, пороги
(spec 0093 §3).

Все шесть таблиц тенантные: канон RLS скопирован с `TenantIsolationCanary`
(`platform/models.py`), RLS-блок — в миграциях 0107 и 0156 (копия канона 0002).

Суммы — `NUMERIC(14,2)` и `Decimal` в валюте отеля, без float. Остаток нигде не хранится:
его считает `numbers.py` из журнала лимитов и закупок (ADR-027 §2). Основание строки журнала
и «что закупаем» — шифртекст канона `platform/field_encryption.py`. Сотрудник — FK на
`users` без каскада: учётки гасятся, а не удаляются (ADR-008 §1).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Index,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

MAX_NAME_CHARS = 80
MONEY = Numeric(precision=14, scale=2, asdecimal=True)


class AllocationKind(enum.StrEnum):
    LIMIT = "limit"  # контролёр задал или поправил лимит
    TRANSFER = "transfer"  # половина переноса между подразделениями


class PurchaseState(enum.StrEnum):
    """Путь закупки (§4): `draft` → `pending` (отправлена, сумма занята) → `approved`
    (последняя подпись) → `closed`; отказ, «на переделку», отзыв — `released`."""

    DRAFT = "draft"
    PENDING = "pending"
    APPROVED = "approved"
    RELEASED = "released"
    CLOSED = "closed"


def _string_enum(enum_class: type[enum.StrEnum], name: str) -> Enum:
    # Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda members: [member.value for member in members],
    )


def tenant_column() -> Mapped[uuid.UUID]:
    return mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )


class Department(Base):
    """Подразделение — кому выделены деньги; не служба заявок (ADR-027 §1)."""

    __tablename__ = "departments"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_departments_tenant_id_name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    name: Mapped[str] = mapped_column(String(MAX_NAME_CHARS))
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class DepartmentOwner(Base):
    """Распорядитель бюджета подразделения (§6): видит его и оформляет его закупки."""

    __tablename__ = "department_owners"
    __table_args__ = (
        UniqueConstraint("department_id", "user_id", name="uq_department_owners_department_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    department_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("departments.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class BudgetArticle(Base):
    """Статья отеля — метка закупки «куда ушли деньги», без своего лимита (§9)."""

    __tablename__ = "budget_articles"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_budget_articles_tenant_id_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    name: Mapped[str] = mapped_column(String(MAX_NAME_CHARS))
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class BudgetAllocation(Base):
    """Строка журнала лимитов — только вставка (§3): ошибку исправляет строка с обратным
    знаком, перенос — пара строк с общим `transfer_id` и нулевой суммой."""

    __tablename__ = "budget_allocations"
    __table_args__ = (
        CheckConstraint("amount <> 0", name="amount_not_zero"),
        CheckConstraint("(kind = 'transfer') = (transfer_id IS NOT NULL)", name="transfer_pair"),
        Index("ix_budget_allocations_department_id", "department_id", "period_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    department_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("departments.id"))
    period_start: Mapped[date] = mapped_column(Date())
    amount: Mapped[Decimal] = mapped_column(MONEY)
    kind: Mapped[AllocationKind] = mapped_column(_string_enum(AllocationKind, "allocation_kind"))
    transfer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    reason_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class Purchase(Base):
    """Закупка — пара служебной записки (§4). `period_start` и `memo_number` пишет отправка;
    `over_limit_by` — насколько отправка вывела подразделение за лимит (None — не вывела).

    `memo_id` — FK на `memos.id` с `SET NULL` только в миграции 0107: модуль записок отсюда
    не импортируется (ADR-027 §3), а записку стирает срок хранения — закупка с номером
    снимком остаётся. Строковый `ForeignKey("memos.id")` здесь нельзя: без загруженных моделей
    записок запись закупки падает (`NoReferencedTableError`); `alembic check` этот FK
    пропускает по имени — `_MIGRATION_ONLY_FOREIGN_KEYS` в `alembic/env.py`."""

    __tablename__ = "purchases"
    __table_args__ = (
        UniqueConstraint("memo_id", name="uq_purchases_memo_id"),
        CheckConstraint("amount > 0", name="amount_positive"),
        Index("ix_purchases_department_id", "department_id", "period_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    memo_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    memo_number: Mapped[str | None] = mapped_column(String(24))
    department_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("departments.id"))
    article_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("budget_articles.id"))
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    period_start: Mapped[date | None] = mapped_column(Date())
    amount: Mapped[Decimal] = mapped_column(MONEY)
    description_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    state: Mapped[PurchaseState] = mapped_column(_string_enum(PurchaseState, "purchase_state"))
    over_limit_by: Mapped[Decimal | None] = mapped_column(MONEY)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # Контролёров позвали на превышение (§5); None — ещё нет или превышения не было.
    overrun_pushed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class BudgetAlert(Base):
    """Порог «израсходовано», пересечённый впервые за период (§5): одна строка — одно
    предупреждение. `pushed_at` — позвали; None — рассылка воркера ещё не дошла."""

    __tablename__ = "budget_alerts"
    __table_args__ = (
        UniqueConstraint(
            "department_id", "period_start", "threshold", name="uq_budget_alerts_department_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = tenant_column()
    department_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("departments.id"))
    period_start: Mapped[date] = mapped_column(Date())
    threshold: Mapped[int] = mapped_column(SmallInteger())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    pushed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
