"""Новости города (spec 0100 §7, #1524): новость ленты с оценкой модели и состояние чтения лент.

Хранятся заголовок, ссылка, источник, дата, аннотация и оценка — 90 дней (`news_ingest.py`);
полного текста статьи нет. Всё от ленты — чужой текст: экран его экранирует, модель читает как
данные. Канон RLS — `TenantIsolationCanary` (`platform/models.py`), RLS-блок — в миграции 0155.
Адрес бывает длиннее предела индекса Postgres, поэтому уникальность держит отпечаток sha256.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import enum_type
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.ports.news_feed import (
    MAX_CURSOR_LENGTH,
    MAX_LINK_LENGTH,
    MAX_SOURCE_LENGTH,
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
)
from hospitality.shared.tenancy import current_tenant_id

# «Почему» и «Что можно сделать» — слова модели, предел инструмента `rate_news_item`.
MAX_RATING_TEXT = 300


class SalesNewsItem(Base):
    """Новость отеля; повтор ленты гасит UNIQUE по ссылке (P-8).

    `useful` — вердикт модели, NULL — не оценена. `rating_started_at` — новость отдана модели:
    одна попытка на новость, чтобы сбой не платил дважды. `rating_deferred_at` — на оценку не
    хватило дневного предела или бюджета. `marked_useful_at` — «Отметить полезной», слово
    менеджера важнее вердикта; `hidden_at` — «Скрыть», у всего отдела. `inquiry_id` — запрос,
    созданный из новости: второй из неё не создаётся.
    """

    __tablename__ = "sales_news_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "link_digest", name="uq_sales_news_items_link"),
        CheckConstraint("(rated_at IS NULL) = (useful IS NULL)", name="rated_has_verdict"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    source: Mapped[str] = mapped_column(String(MAX_SOURCE_LENGTH))
    link: Mapped[str] = mapped_column(String(MAX_LINK_LENGTH))
    link_digest: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH))
    summary: Mapped[str] = mapped_column(String(MAX_SUMMARY_LENGTH))
    # Время публикации; лента его не дала — NULL, на экране — когда новость увидели.
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)
    rating_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    rating_deferred_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    rated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    useful: Mapped[bool | None] = mapped_column(Boolean())
    department: Mapped[SalesDepartment | None] = mapped_column(
        enum_type(SalesDepartment, "sales_department")
    )
    why: Mapped[str | None] = mapped_column(String(MAX_RATING_TEXT))
    action: Mapped[str | None] = mapped_column(String(MAX_RATING_TEXT))
    marked_useful_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    marked_useful_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    hidden_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    hidden_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="SET NULL"), index=True
    )


class SalesNewsFeed(Base):
    """Чтение ленты: курсор адаптера и последняя попытка. `failed_since` — с какого времени лента
    не читается; удачное чтение снимает."""

    __tablename__ = "sales_news_feeds"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    source_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(MAX_SOURCE_LENGTH))
    cursor: Mapped[str | None] = mapped_column(String(MAX_CURSOR_LENGTH))
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime())
    failed_since: Mapped[datetime | None] = mapped_column(UTCDateTime())
