"""Отчёт о рынке (spec 0100 §8, #1525): числа отеля и конкурентной группы за период.

Строка — снимок одного загруженного файла: хранятся числа, файл — нет. Повторная загрузка
того же периода — новая строка, в силе последняя. Данных людей нет: кто загрузил, пишет лог
(`sales.market_report_uploaded`). Канон RLS — `TenantIsolationCanary` (`platform/models.py`).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Numeric, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


def _money() -> Mapped[Decimal]:
    return mapped_column(Numeric(12, 2))


def _percent() -> Mapped[Decimal]:
    return mapped_column(Numeric(5, 2))


def _index() -> Mapped[Decimal]:
    return mapped_column(Numeric(16, 1))


class SalesMarketReport(Base):
    """Снимок отчёта о рынке за `[period_start, period_end]`; `backend` — адаптер, который
    разобрал файл (`fake` — учебный режим)."""

    __tablename__ = "sales_market_reports"
    __table_args__ = (CheckConstraint("period_end >= period_start", name="period_ordered"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    period_start: Mapped[date] = mapped_column(Date())
    period_end: Mapped[date] = mapped_column(Date(), index=True)
    currency: Mapped[str] = mapped_column(String(3))
    hotel_occupancy: Mapped[Decimal] = _percent()
    hotel_adr: Mapped[Decimal] = _money()
    hotel_revpar: Mapped[Decimal] = _money()
    market_occupancy: Mapped[Decimal] = _percent()
    market_adr: Mapped[Decimal] = _money()
    market_revpar: Mapped[Decimal] = _money()
    occupancy_index: Mapped[Decimal] = _index()
    adr_index: Mapped[Decimal] = _index()
    revpar_index: Mapped[Decimal] = _index()
    backend: Mapped[str] = mapped_column(String(16))
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
