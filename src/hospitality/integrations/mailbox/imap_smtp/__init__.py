"""Адаптер `imap_smtp` порта ящика отдела (spec 0100 §3, #1523): IMAP и SMTP ящика отеля."""

from __future__ import annotations

from hospitality.integrations.mailbox.imap_smtp.accounts import (
    MailboxAccountSettings,
    MailboxCredentials,
    MailServer,
    list_accounts,
    load_account,
    remove_account,
    save_account,
)
from hospitality.integrations.mailbox.imap_smtp.adapter import ImapSmtpMailboxAdapter

__all__ = [
    "ImapSmtpMailboxAdapter",
    "MailServer",
    "MailboxAccountSettings",
    "MailboxCredentials",
    "list_accounts",
    "load_account",
    "remove_account",
    "save_account",
]
