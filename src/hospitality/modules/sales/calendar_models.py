"""ORM-модель личной ссылки на ленту календаря «Продаж» (spec 0100 §9, #1526).

Таблица тенантная: канон RLS скопирован с `TenantIsolationCanary` (`platform/models.py`),
RLS-блок — в миграции 0130 (копия канона 0002). Ссылка одна на сотрудника в отеле:
«Подписаться на календарь» заменяет прежнюю, «Отозвать ссылку» удаляет строку. Самого токена
в базе нет — только SHA-256 (ADR-008, как у приглашения): по копии базы ленту не открыть.
Сотрудник — id учётки без каскада (учётку не удаляют, ADR-008).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class SalesCalendarToken(Base):
    """Чья лента и хэш её токена; `created_at` — когда выдана (экран «Мои дела»)."""

    __tablename__ = "sales_calendar_tokens"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_sales_calendar_tokens_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
