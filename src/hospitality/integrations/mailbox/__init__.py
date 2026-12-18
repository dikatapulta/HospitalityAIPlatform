"""Адаптеры порта почтового ящика отдела (spec 0100 §3, ADR-030 п. 3) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.mailbox.fake import FakeMailboxAdapter
from hospitality.shared.config import Settings
from hospitality.shared.ports.mailbox import MailboxPort

__all__ = ["FakeMailboxAdapter", "build_mailbox"]


def build_mailbox(settings: Settings) -> MailboxPort:
    """Адаптер по `MAILBOX_BACKEND` — зовёт только composition root.

    `imap_smtp` (#1523) добавится сюда строкой.
    """
    match settings.mailbox_backend:
        case "fake":
            return FakeMailboxAdapter()
