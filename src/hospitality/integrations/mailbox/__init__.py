"""Адаптеры порта почтового ящика отдела (spec 0100 §3, ADR-030 п. 3) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.mailbox.fake import FakeMailboxAdapter
from hospitality.integrations.mailbox.imap_smtp import ImapSmtpMailboxAdapter
from hospitality.shared.config import Settings
from hospitality.shared.ports.mailbox import MailboxPort

__all__ = ["FakeMailboxAdapter", "ImapSmtpMailboxAdapter", "build_mailbox"]


def build_mailbox(settings: Settings) -> MailboxPort:
    """Адаптер по `MAILBOX_BACKEND` — зовёт только composition root.

    `ms_graph` (Microsoft 365) добавится сюда строкой, когда IT отеля ответит, где почта.
    """
    match settings.mailbox_backend:
        case "fake":
            return FakeMailboxAdapter()
        case "imap_smtp":
            return ImapSmtpMailboxAdapter()
