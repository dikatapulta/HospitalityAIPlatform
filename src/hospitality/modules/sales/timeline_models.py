"""ORM-модели ленты запроса (spec 0098 §7, Н-4, #1602): запись общения, журнал смен статуса,
журнал объединений.

Лента запроса собирается при чтении из строк всех частей раздела (`timeline.py`): своей
таблицы-ленты нет, чтобы письмо, задача или поступление не жили двумя копиями. Своя строка
нужна только тому, чего нигде больше нет: звонку, встрече и показу, смене статуса (у запроса
хранится только нынешний) и объединению дублей.

Таблицы тенантные, RLS-канон (миграция 0122). Сотрудник — id учётки без каскада (ADR-008).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import CheckConstraint, ForeignKey, LargeBinary, String, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.modules.sales.models import InquiryStatus, enum_type
from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id

NOTES_TABLE: Final = "sales_notes"


class NoteKind(enum.StrEnum):
    """Что записал менеджер (§7, «История общения»)."""

    CALL = "call"
    MEETING = "meeting"
    SHOWING = "showing"


class MergeKind(enum.StrEnum):
    """Что объединили: два запроса об одной продаже или две карточки одного клиента."""

    INQUIRY = "inquiry"
    CLIENT = "client"


class SalesNote(Base):
    """Запись общения: звонок, встреча, показ зала или номеров — когда, с кем, о чём, что обещали.

    «С кем» — контактное лицо клиента (`contact_id`) или словами менеджера; «о чём» и «что
    обещали» — тоже слова менеджера о людях клиента: шифртекст (`platform/field_encryption`,
    AAD строки), как «Что помнить». Обещание со сроком — задача (`promise_task_id`). После срока
    хранения или стирания тексты — NULL, `anonymized_at` — когда (spec 0108 §5)."""

    __tablename__ = NOTES_TABLE

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[NoteKind] = mapped_column(enum_type(NoteKind, "sales_note_kind"))
    happened_at: Mapped[datetime] = mapped_column(UTCDateTime())
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_contacts.id", ondelete="SET NULL"), index=True
    )
    with_whom_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    about_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    promise_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary())
    promise_task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_tasks.id", ondelete="SET NULL")
    )
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    anonymized_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SalesStatusChange(Base):
    """Смена статуса запроса — строка ленты «В работе → Ждём клиента». У запроса хранится
    только нынешний статус; журнал пишет `status_journal.apply_status` той же транзакцией.
    `by_user_id` NULL — статус сменила программа. Без ПД клиента: статусы и ключ причины."""

    __tablename__ = "sales_status_changes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    inquiry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    from_status: Mapped[InquiryStatus] = mapped_column(
        enum_type(InquiryStatus, "sales_inquiry_status")
    )
    to_status: Mapped[InquiryStatus] = mapped_column(
        enum_type(InquiryStatus, "sales_inquiry_status")
    )
    lost_reason: Mapped[str | None] = mapped_column(String(32))
    by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class SalesMerge(Base):
    """Объединение дублей (§7): что осталось, что ушло, сколько строк перенесено. Отмены нет.

    Запрос: оба остаются в базе — второй закрыт отказом «Дубль», `merged_inquiry_id` ведёт на
    него. Клиент: вторая карточка удалена, после переноса у неё ничего не осталось; её id —
    без FK (`merged_client_id`), имени в журнале нет — у частного заказчика оно ПД. `moved` —
    `{таблица: число строк}`, без содержимого."""

    __tablename__ = "sales_merges"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'inquiry') = (kept_inquiry_id IS NOT NULL AND merged_inquiry_id IS NOT NULL)",
            name="inquiry_merge_has_inquiries",
        ),
        CheckConstraint(
            "(kind = 'client') = (kept_client_id IS NOT NULL AND merged_client_id IS NOT NULL)",
            name="client_merge_has_clients",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    kind: Mapped[MergeKind] = mapped_column(enum_type(MergeKind, "sales_merge_kind"))
    kept_inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    merged_inquiry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_inquiries.id", ondelete="CASCADE"), index=True
    )
    kept_client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_clients.id", ondelete="CASCADE"), index=True
    )
    merged_client_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    moved: Mapped[dict[str, Any]] = mapped_column(
        JSONB(), default=dict, server_default=text("'{}'::jsonb")
    )
    by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
