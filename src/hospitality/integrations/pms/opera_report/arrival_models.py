"""Таблица адаптера Opera: последний принятый отчёт заездов отеля (spec 0101 §3).

Тенантная таблица по канону `TenantIsolationCanary` (P-4, ADR-003): RLS — в миграции
0140; `tenant_id` по умолчанию — из `tenant_context`. Своя таблица, а не колонки
`pms_report_feeds`: в ней почта гостя, и шаг воркера стирает её отдельно от остального.
Токен загрузки — общий, в `pms_report_feeds`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, LargeBinary, String, Uuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime
from hospitality.shared.tenancy import current_tenant_id


class PmsArrivalReport(Base):
    """Строка на отель: последний принятый отчёт заездов; первый файл её заводит.

    `rows` — массив `{booking_ref, arrival}`; `contacts_ciphertext` — JSON
    `{booking_ref: {email, lang}}` шифртекстом (`platform/field_encryption`, AAD —
    отель, таблица, `source_id`): пусто, когда письма выключены, когда почты в файле
    нет и после стирания (`purge_arrival_contacts`).
    """

    __tablename__ = "pms_arrival_reports"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    taken_at: Mapped[datetime] = mapped_column(UTCDateTime())
    content_sha256: Mapped[str] = mapped_column(String(64))
    rows: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(), default=list, server_default=sql_text("'[]'::jsonb")
    )
    contacts_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
