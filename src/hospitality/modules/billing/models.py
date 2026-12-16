"""ORM-модели модуля billing: тариф, ведомость, отметки (spec 0097 §2.2–2.4).

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0101 (копия канона 0002). Все три — только вставка: право UPDATE у
роли приложения отозвано той же миграцией (план, Phase 3: «неизменяемость финансовых
записей»), поэтому `SELECT … FOR UPDATE` здесь не работает — порядок держат уникальные
ограничения. Деньги — `Numeric`, а не float; валюта — код ISO 4217 рядом с суммой.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

# Сумма в валюте тарифа: до 999 999 999 999.99 — с запасом на сеть отелей.
MONEY = Numeric(14, 2)


class StatementMarkKind(enum.StrEnum):
    """Отметка оператора на ведомости (§2.4): счёт выставлен, затем оплачен."""

    ISSUED = "issued"
    PAID = "paid"


# Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
mark_kind_column_type = Enum(
    StatementMarkKind,
    name="billing_statement_mark_kind",
    native_enum=False,
    length=8,
    values_callable=lambda members: [member.value for member in members],
)


class BillingPlan(Base):
    """Тариф отеля с первого числа месяца `starts_on` (§2.2). Не правится: смена — новая
    запись; на месяц действует последняя по `starts_on`, затем по `created_at`."""

    __tablename__ = "billing_plans"
    __table_args__ = (Index("ix_billing_plans_tenant_id_starts_on", "tenant_id", "starts_on"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    starts_on: Mapped[date] = mapped_column(Date())
    currency: Mapped[str] = mapped_column(String(3))
    room_count: Mapped[int] = mapped_column(Integer())
    price_per_room: Mapped[Decimal] = mapped_column(MONEY)
    included_llm_usd: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    price_per_extra_llm_usd: Mapped[Decimal] = mapped_column(MONEY)
    included_stays: Mapped[int] = mapped_column(Integer())
    price_per_stay: Mapped[Decimal] = mapped_column(MONEY)
    note: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class BillingStatement(Base):
    """Ведомость за месяц, одна редакция (§2.3): снимки счётчиков и тарифа, строки, итог.

    Исправление — следующая `revision` того же месяца с причиной; прежняя остаётся.
    `usage`, `tariff`, `lines` — JSON схем `UsageCounts`, `BillingPlanRead`,
    `StatementLine`: документ хранит то, по чему посчитан, и не зависит от будущих правок
    тарифа. FK на тариф — без каскада: тариф, на который опирается ведомость, не исчезает.
    """

    __tablename__ = "billing_statements"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "month",
            "revision",
            name="uq_billing_statements_tenant_id_month_revision",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    month: Mapped[date] = mapped_column(Date())
    revision: Mapped[int] = mapped_column(SmallInteger())
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("billing_plans.id"), index=True)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB())
    tariff: Mapped[dict[str, Any]] = mapped_column(JSONB())
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSONB())
    total: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3))
    reason: Mapped[str | None] = mapped_column(Text())
    composed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class BillingStatementMark(Base):
    """Отметка оператора на редакции ведомости (§2.4) — строка журнала, только вставка.

    Одна отметка вида на редакцию: повтор — `ON CONFLICT DO NOTHING`, а не вторая строка.
    """

    __tablename__ = "billing_statement_marks"
    __table_args__ = (
        UniqueConstraint(
            "statement_id", "kind", name="uq_billing_statement_marks_statement_id_kind"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    statement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_statements.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[StatementMarkKind] = mapped_column(mark_kind_column_type)
    note: Mapped[str | None] = mapped_column(String(200))
    marked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
