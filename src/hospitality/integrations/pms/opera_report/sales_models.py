"""Таблица адаптера Opera для отчётов «Продаж» (spec 0100 §2, миграции 0145, 0148).

Тенантная таблица по канону `TenantIsolationCanary` (P-4, ADR-003): RLS — в миграции, `tenant_id`
по умолчанию — из `tenant_context`. Своя, а не колонки `pms_report_feeds`: у каждого файла
адаптера своя строка и свой ход, токен загрузки остаётся там.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime
from hospitality.shared.tenancy import current_tenant_id


class SalesReport(enum.StrEnum):
    """Вид файла: наличие по категориям, блоки групп или выручка по источникам."""

    AVAILABILITY_BY_TYPE = "availability_by_type"
    BLOCKS = "blocks"
    PRODUCTION = "production"


class PmsSalesFeed(Base):
    """Последний принятый файл вида `report` у тенанта; заменяется целиком каждым принятым.

    `rows` — у наличия массив `{night, room_type, free_rooms}` по возрастанию (ночь, категория);
    у блоков — массив блоков `{block_code, arrival, departure, status, cutoff, room_types}`, где
    `room_types` — `{room_type, rooms, picked_up, arrived, cancelled}`; у выручки — массив
    `{month, segment, source, company, room_nights, revenue}`, сумма — строкой, `company` пусто
    у частных лиц. `content_sha256` — для повтора того же файла в пределах минуты
    (`DUPLICATE_WINDOW`).
    """

    __tablename__ = "pms_sales_feeds"
    __table_args__ = (
        CheckConstraint(
            "report IN ('availability_by_type', 'blocks', 'production')", name="report_known"
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    report: Mapped[str] = mapped_column(String(32), primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    taken_at: Mapped[datetime] = mapped_column(UTCDateTime())
    content_sha256: Mapped[str] = mapped_column(String(64))
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSONB())
