"""Сторож отчётов Opera для «Продаж» (spec 0100 §2, миграции 0145, 0148): эпизод молчания
каждого вида.

Тенантная таблица по канону `TenantIsolationCanary` (P-4, ADR-003). Сами отчёты — у адаптера PMS
(`pms_sales_feeds`), модуль читает их только через порт; здесь — лишь когда команде ушёл алерт.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime
from hospitality.shared.tenancy import current_tenant_id


class PmsReport(enum.StrEnum):
    """Вид отчёта Opera для «Продаж»: наличие по категориям, блоки групп или выручка
    по источникам."""

    AVAILABILITY_BY_TYPE = "availability_by_type"
    BLOCKS = "blocks"
    PRODUCTION = "production"


class SalesPmsReportState(Base):
    """`silence_alerted_at` — эпизод «отчёт не приходит» уже назван команде (ERR-SALES-080);
    свежий отчёт эпизод закрывает (NULL)."""

    __tablename__ = "sales_pms_report_state"
    __table_args__ = (
        CheckConstraint(
            "report IN ('availability_by_type', 'blocks', 'production')", name="report_known"
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    report: Mapped[str] = mapped_column(String(32), primary_key=True)
    silence_alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
