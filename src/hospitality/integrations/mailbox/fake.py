"""Fake-адаптер почтового ящика (ADR-007, spec 0100 §3): ящики в памяти процесса.

Обычный адаптер порта `MailboxPort`: тот же контракт и те же контрактные тесты, что у живых
(`imap_smtp` — #1523, `ms_graph`). У ящика отеля — входящие, которые тесты и dev пополняют
`deliver`, и «Отправленные», куда ложится каждое отправленное письмо. Курсор — число уже
отданных писем строкой.

Сбои отправки задаёт тест: `reject_next_send` — сервер отказал; `break_next_send` — связь
оборвалась после передачи письма (дошло оно или нет и читается ли папка «Отправленные»).

Для тестов, dev, staging и показа: письма клиентам не уходят — раздел говорит об этом
плашкой «Учебный режим». Память у каждого процесса своя.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from hospitality.shared.ports.mailbox import (
    IncomingMail,
    MailBatch,
    MailboxUnavailableError,
    OutgoingMail,
    SendOutcome,
    SentMail,
    UnknownCursorError,
    build_message_id,
    normalize_address,
)

DEFAULT_BATCH_SIZE: Final = 100

type _Box = tuple[uuid.UUID, str]


@dataclass(frozen=True)
class _Break:
    """Обрыв связи после передачи: `delivered` — письмо всё-таки легло в «Отправленные»,
    `sent_folder_readable` — адаптер смог в них заглянуть."""

    delivered: bool
    sent_folder_readable: bool


class FakeMailboxAdapter:
    backend = "fake"

    def __init__(self, *, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self._batch_size = batch_size
        self._inbox: dict[_Box, list[IncomingMail]] = {}
        self._sent: dict[_Box, dict[str, OutgoingMail]] = {}
        self._reject_next: dict[_Box, bool] = {}
        self._break_next: dict[_Box, _Break] = {}
        self._available = True

    async def fetch_messages(
        self, tenant_id: uuid.UUID, mailbox: str, *, cursor: str | None
    ) -> MailBatch:
        if not self._available:
            raise MailboxUnavailableError("unreachable")
        journal = self._inbox.get(_box(tenant_id, mailbox), [])
        start = _offset(cursor, len(journal))
        end = min(start + self._batch_size, len(journal))
        return MailBatch(messages=tuple(journal[start:end]), cursor=str(end))

    async def send_message(
        self, tenant_id: uuid.UUID, mailbox: str, message: OutgoingMail, *, idempotency_key: str
    ) -> SentMail:
        box = _box(tenant_id, mailbox)
        message_id = build_message_id(idempotency_key, mailbox)
        sent = self._sent.setdefault(box, {})
        if message_id in sent:
            return SentMail(
                message_id=message_id, outcome=SendOutcome.SENT, sent_at=datetime.now(UTC)
            )
        if not self._available or self._reject_next.pop(box, False):
            return SentMail(message_id=message_id, outcome=SendOutcome.FAILED)
        broken = self._break_next.pop(box, None)
        if broken is None or broken.delivered:
            sent[message_id] = message
        if broken is not None and not (broken.delivered and broken.sent_folder_readable):
            return SentMail(message_id=message_id, outcome=SendOutcome.UNKNOWN)
        return SentMail(message_id=message_id, outcome=SendOutcome.SENT, sent_at=datetime.now(UTC))

    async def check(self) -> bool:
        return self._available

    # --- Ящик отеля: правки тестов и dev ---------------------------------

    def deliver(self, tenant_id: uuid.UUID, mailbox: str, mail: IncomingMail) -> None:
        """Пришло письмо: оно уйдёт следующим `fetch_messages` после курсора."""
        self._inbox.setdefault(_box(tenant_id, mailbox), []).append(mail)

    def sent(self, tenant_id: uuid.UUID, mailbox: str) -> dict[str, OutgoingMail]:
        """«Отправленные» ящика: `Message-ID` → письмо."""
        return dict(self._sent.get(_box(tenant_id, mailbox), {}))

    def inbox_size(self, tenant_id: uuid.UUID, mailbox: str) -> int:
        return len(self._inbox.get(_box(tenant_id, mailbox), []))

    def reject_next_send(self, tenant_id: uuid.UUID, mailbox: str) -> None:
        """Следующую отправку сервер отклонит: `failed`, письма нет."""
        self._reject_next[_box(tenant_id, mailbox)] = True

    def break_next_send(
        self,
        tenant_id: uuid.UUID,
        mailbox: str,
        *,
        delivered: bool,
        sent_folder_readable: bool = True,
    ) -> None:
        """Следующая отправка оборвётся после передачи письма."""
        self._break_next[_box(tenant_id, mailbox)] = _Break(delivered, sent_folder_readable)

    def set_available(self, available: bool) -> None:
        """Ящик перестал отвечать (`False`) или снова отвечает."""
        self._available = available


def _box(tenant_id: uuid.UUID, mailbox: str) -> _Box:
    return tenant_id, normalize_address(mailbox)


def _offset(cursor: str | None, journal_length: int) -> int:
    """Курсор Fake — число отданных писем; чужой или из будущего — `UnknownCursorError`."""
    if cursor is None:
        return 0
    if not cursor.isdigit() or int(cursor) > journal_length:
        raise UnknownCursorError("cursor was not issued by this mailbox")
    return int(cursor)
