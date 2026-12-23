"""Таблица адаптера IMAP/SMTP: ящики отдела отеля и как к ним войти (spec 0100 §3, #1523).

Тенантная таблица по канону `TenantIsolationCanary` (P-4, ADR-003): RLS — в миграции 0128,
`tenant_id` по умолчанию — из `tenant_context`. Своя у адаптера, а не у модуля `sales`: модуль
знает ящик по адресу (`TenantConfig.sales.mailboxes`), а сервер, логин и пароль — дело
адаптера (P-3). Пароль — шифртекст канона `platform/field_encryption.py` с AAD строки
(FOUNDATION §11: ключи интеграций тенантов шифруются в БД); строку заводит суперадмин
командой `python -m hospitality.tools.mailbox_account`.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Final

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.ports.mailbox import MAX_ADDRESS_LENGTH
from hospitality.shared.tenancy import current_tenant_id

ACCOUNTS_TABLE: Final = "mailbox_accounts"
SECRET_COLUMN: Final = "secret_ciphertext"  # noqa: S105 — имя колонки, а не пароль
MAX_HOST_LENGTH: Final = 253
MAX_FOLDER_LENGTH: Final = 255


class MailboxAccount(Base):
    """Строка на ящик отеля: адрес (как в конфиге отдела), серверы IMAP и SMTP, логин и пароль.

    `*_security` — `ssl` (TLS с первого байта: 993, 465) или `starttls` (переход на TLS
    командой: 143, 587); открытого соединения нет — пароль по сети открытым не ходит.
    `save_to_sent` — класть ли отправленное в «Отправленные» самим: сервер, который делает это
    сам (Gmail, Microsoft 365), получил бы второй экземпляр. `sent_folder` — имя папки
    «Отправленные» на сервере, как его отдаёт LIST; пусто — папку ищет адаптер. `read_since` —
    письма, пришедшие во «Входящие» раньше этой даты, не читаются: история ящика не нужна.
    """

    __tablename__ = ACCOUNTS_TABLE
    __table_args__ = (
        UniqueConstraint("tenant_id", "address", name="uq_mailbox_accounts_address"),
        CheckConstraint("imap_security IN ('ssl', 'starttls')", name="imap_security"),
        CheckConstraint("smtp_security IN ('ssl', 'starttls')", name="smtp_security"),
        CheckConstraint("imap_port BETWEEN 1 AND 65535", name="imap_port"),
        CheckConstraint("smtp_port BETWEEN 1 AND 65535", name="smtp_port"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    address: Mapped[str] = mapped_column(String(MAX_ADDRESS_LENGTH))
    imap_host: Mapped[str] = mapped_column(String(MAX_HOST_LENGTH))
    imap_port: Mapped[int] = mapped_column(Integer())
    imap_security: Mapped[str] = mapped_column(String(8))
    smtp_host: Mapped[str] = mapped_column(String(MAX_HOST_LENGTH))
    smtp_port: Mapped[int] = mapped_column(Integer())
    smtp_security: Mapped[str] = mapped_column(String(8))
    username: Mapped[str] = mapped_column(String(MAX_ADDRESS_LENGTH))
    secret_ciphertext: Mapped[bytes] = mapped_column(LargeBinary())
    save_to_sent: Mapped[bool] = mapped_column(
        Boolean(), default=True, server_default=sql_text("true")
    )
    sent_folder: Mapped[str | None] = mapped_column(String(MAX_FOLDER_LENGTH))
    read_since: Mapped[date] = mapped_column(Date())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
