"""Ящики отеля адаптера IMAP/SMTP: типизированный конфиг и строки `mailbox_accounts` (#1523).

Пароль ящика — только шифртекстом (`platform/field_encryption`, AAD строки); открытым он живёт
в памяти процесса на время одного соединения и не попадает ни в лог, ни в `repr`.
Заводит, меняет и убирает ящик суперадмин командой `python -m hospitality.tools.mailbox_account`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select

from hospitality.integrations.mailbox.imap_smtp.models import (
    ACCOUNTS_TABLE,
    MAX_FOLDER_LENGTH,
    MAX_HOST_LENGTH,
    SECRET_COLUMN,
    MailboxAccount,
)
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.ports.mailbox import MAX_ADDRESS_LENGTH, normalize_address
from hospitality.shared.tenancy import tenant_context

type Security = Literal["ssl", "starttls"]
_HOST_PATTERN = r"^[A-Za-z0-9.-]+$"


class MailServer(BaseModel):
    """Сервер IMAP или SMTP: имя, порт, способ TLS. Открытого соединения нет."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    host: str = Field(min_length=1, max_length=MAX_HOST_LENGTH, pattern=_HOST_PATTERN)
    port: int = Field(ge=1, le=65535)
    security: Security


class MailboxAccountSettings(BaseModel):
    """Всё о ящике, кроме пароля: так его показывает `list` команды.

    `read_since` — письма, пришедшие раньше этой даты, в раздел не идут. Не задана — при
    заведении ящика вчерашняя, при замене серверов или пароля прежняя (`save_account`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    address: str = Field(min_length=3, max_length=MAX_ADDRESS_LENGTH)
    imap: MailServer
    smtp: MailServer
    username: str = Field(min_length=1, max_length=MAX_ADDRESS_LENGTH)
    save_to_sent: bool = True
    sent_folder: str | None = Field(default=None, min_length=1, max_length=MAX_FOLDER_LENGTH)
    read_since: date | None = None

    @field_validator("address")
    @classmethod
    def _normalized(cls, value: str) -> str:
        return normalize_address(value)


@dataclass(frozen=True)
class MailboxCredentials:
    """Ящик с паролем — только для соединения; `repr` пароля не показывает."""

    tenant_id: uuid.UUID
    settings: MailboxAccountSettings
    password: str = field(repr=False)


def _aad(tenant_id: uuid.UUID, row_id: uuid.UUID) -> str:
    return field_aad(tenant_id, ACCOUNTS_TABLE, row_id, SECRET_COLUMN)


def _settings(row: MailboxAccount) -> MailboxAccountSettings:
    return MailboxAccountSettings(
        address=row.address,
        imap=MailServer.model_validate(
            {"host": row.imap_host, "port": row.imap_port, "security": row.imap_security}
        ),
        smtp=MailServer.model_validate(
            {"host": row.smtp_host, "port": row.smtp_port, "security": row.smtp_security}
        ),
        username=row.username,
        save_to_sent=row.save_to_sent,
        sent_folder=row.sent_folder,
        read_since=row.read_since,
    )


async def save_account(
    tenant_id: uuid.UUID, settings: MailboxAccountSettings, password: str
) -> bool:
    """Завести ящик или заменить его серверы и пароль; вернуть `True`, если ящик новый."""
    if not password:
        raise ValueError("mailbox password must not be empty")
    with tenant_context(tenant_id):
        async with session_scope() as session:
            row = await session.scalar(
                select(MailboxAccount)
                .where(MailboxAccount.address == settings.address)
                .with_for_update()
            )
            created = row is None
            if row is None:
                row = MailboxAccount(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    address=settings.address,
                    # Накануне: SINCE сравнивает дни по часам сервера почты, и утро дня
                    # подключения у сервера западнее UTC — ещё вчера.
                    read_since=utc_now().date() - timedelta(days=1),
                )
                session.add(row)
            if settings.read_since is not None:
                row.read_since = settings.read_since
            row.imap_host, row.imap_port = settings.imap.host, settings.imap.port
            row.imap_security = settings.imap.security
            row.smtp_host, row.smtp_port = settings.smtp.host, settings.smtp.port
            row.smtp_security = settings.smtp.security
            row.username = settings.username
            row.save_to_sent = settings.save_to_sent
            row.sent_folder = settings.sent_folder
            row.secret_ciphertext = encrypt_field(password, _aad(tenant_id, row.id))
            row.updated_at = utc_now()
    return created


async def load_account(tenant_id: uuid.UUID, address: str) -> MailboxCredentials | None:
    """Ящик отеля с паролем; не заведён — `None`. Ключ не тот — ERR-FILES-005."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            row = await session.scalar(
                select(MailboxAccount).where(MailboxAccount.address == normalize_address(address))
            )
    if row is None:
        return None
    password = decrypt_field(row.secret_ciphertext, _aad(tenant_id, row.id))
    return MailboxCredentials(tenant_id=tenant_id, settings=_settings(row), password=password)


async def list_accounts(tenant_id: uuid.UUID) -> list[MailboxAccountSettings]:
    """Ящики отеля без паролей — по адресу."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(select(MailboxAccount).order_by(MailboxAccount.address))
            return [_settings(row) for row in rows]


async def remove_account(tenant_id: uuid.UUID, address: str) -> bool:
    """Убрать ящик отеля; не было — `False`."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            removed = await session.scalar(
                delete(MailboxAccount)
                .where(MailboxAccount.address == normalize_address(address))
                .returning(MailboxAccount.id)
            )
    return removed is not None


async def accounts_by_tenant() -> dict[uuid.UUID, list[str]]:
    """Адреса заведённых ящиков всех отелей — для `check()` адаптера."""
    async with platform_session_scope() as session:
        tenant_ids = list(await session.scalars(select(Tenant.id)))
    found: dict[uuid.UUID, list[str]] = {}
    for tenant_id in tenant_ids:
        if addresses := [item.address for item in await list_accounts(tenant_id)]:
            found[tenant_id] = addresses
    return found
