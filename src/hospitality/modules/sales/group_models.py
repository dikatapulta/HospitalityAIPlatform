"""ORM-модели группы (spec 0098 §6): сроки, версии списка гостей, лист для служб и «Принято».

Таблицы тенантные, канон RLS — `TenantIsolationCanary` (`platform/models.py`), RLS-блок —
в миграции 0119 (копия канона 0002). Всё живёт, пока жив запрос (каскад). Файл списка не
хранится (spec 0108 §5): версия — разобранные строки и отпечаток их содержания, по которому тот
же файл второй версии не даёт.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import enum_type
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

# Ячейка таблицы файла не длиннее 100 знаков (`platform/file_table.MAX_CELL_CHARS`).
ROOMING_TEXT_LENGTH = 100


class PmsRowStatus(enum.StrEnum):
    """Результат загрузки строки списка в PMS — отметка менеджера по строке (§6)."""

    ACCEPTED = "accepted"  # «В PMS»
    REJECTED = "rejected"  # «PMS не приняла» — с причиной
    MANUAL = "manual"  # «Поправить в PMS руками»


class SalesGroup(Base):
    """Сроки группы, поставленные рукой (§6). Пусто — срок считается по правилу отеля
    (`TenantConfig.sales.*_days` до заезда) или не задан. Одна строка на запрос."""

    __tablename__ = "sales_groups"
    __table_args__ = (UniqueConstraint("inquiry_id", name="uq_sales_groups_inquiry_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE")
    )
    hold_until: Mapped[date | None] = mapped_column(Date())
    prepayment_due: Mapped[date | None] = mapped_column(Date())
    final_list_due: Mapped[date | None] = mapped_column(Date())
    free_reduction_until: Mapped[date | None] = mapped_column(Date())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))


class SalesRoomingVersion(Base):
    """Версия списка гостей — одна загрузка (§6). `content_hash` — отпечаток строк: тот же
    список второй версии не даёт. Замечания проверки — коды и номера строк файла, без имён."""

    __tablename__ = "sales_rooming_versions"
    __table_args__ = (
        UniqueConstraint("inquiry_id", "version", name="uq_sales_rooming_versions_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer())
    content_hash: Mapped[str] = mapped_column(String(64))
    rows_count: Mapped[int] = mapped_column(Integer())
    rooms_count: Mapped[int] = mapped_column(Integer())
    remarks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(), default=list, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))


class SalesRoomingRow(Base):
    """Строка списка гостей — только колонки шаблона (§6): паспортов и дат рождения нет.
    ПД гостя (PII_REGISTRY): срок — как у данных гостя, от выезда группы (spec 0108 §5)."""

    __tablename__ = "sales_rooming_rows"
    __table_args__ = (
        CheckConstraint(
            "(pms_status = 'rejected') = (pms_reason IS NOT NULL)", name="rejected_has_reason"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_rooming_versions.id", ondelete="CASCADE"), index=True
    )
    line: Mapped[int] = mapped_column(Integer())
    last_name: Mapped[str] = mapped_column(String(ROOMING_TEXT_LENGTH))
    first_name: Mapped[str | None] = mapped_column(String(ROOMING_TEXT_LENGTH))
    room_type: Mapped[str | None] = mapped_column(String(ROOMING_TEXT_LENGTH))
    check_in: Mapped[date | None] = mapped_column(Date())
    check_out: Mapped[date | None] = mapped_column(Date())
    roommate: Mapped[str | None] = mapped_column(String(ROOMING_TEXT_LENGTH))
    note: Mapped[str | None] = mapped_column(String(ROOMING_TEXT_LENGTH))
    pms_status: Mapped[PmsRowStatus | None] = mapped_column(
        enum_type(PmsRowStatus, "sales_pms_row_status")
    )
    pms_reason: Mapped[str | None] = mapped_column(String(200))
    pms_marked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    pms_marked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class SalesSheet(Base):
    """Версия листа для служб — «Лист заезда группы» (§6). Отправка публикует версию службам
    `services` (ключи служб отеля на момент отправки); правка — новая версия со строками
    «что изменилось» и новым кругом «Принято». Денег и контактов клиента в листе нет;
    «Пожелания», «Питание» — текст менеджера, уходит с лентой запроса (spec 0108 §5)."""

    __tablename__ = "sales_sheets"
    __table_args__ = (
        UniqueConstraint("inquiry_id", "version", name="uq_sales_sheets_version"),
        CheckConstraint("departure_date > arrival_date", name="departure_after_arrival"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer())
    arrival_date: Mapped[date] = mapped_column(Date())
    arrival_time: Mapped[str | None] = mapped_column(String(5))
    departure_date: Mapped[date] = mapped_column(Date())
    guests: Mapped[int] = mapped_column(Integer())
    # Номера по типам: [{"room_type": "Стандарт", "rooms": 12}, …].
    rooms: Mapped[list[dict[str, Any]]] = mapped_column(JSONB())
    early_check_in: Mapped[str | None] = mapped_column(String(200))
    late_check_out: Mapped[str | None] = mapped_column(String(200))
    meals: Mapped[str | None] = mapped_column(String(500))
    wishes: Mapped[str | None] = mapped_column(String(1000))
    manager_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    services: Mapped[list[str]] = mapped_column(ARRAY(String(63)))
    rooming_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_rooming_versions.id", ondelete="SET NULL")
    )
    changes: Mapped[list[str]] = mapped_column(
        JSONB(), default=list, server_default=text("'[]'::jsonb")
    )
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    sent_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class SalesSheetAck(Base):
    """«Принято» службы по версии листа: одна отметка службы на версию — кто и когда."""

    __tablename__ = "sales_sheet_acks"
    __table_args__ = (
        UniqueConstraint("sheet_id", "service_key", name="uq_sales_sheet_acks_service"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    sheet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_sheets.id", ondelete="CASCADE"), index=True
    )
    service_key: Mapped[str] = mapped_column(String(63))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    acked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
