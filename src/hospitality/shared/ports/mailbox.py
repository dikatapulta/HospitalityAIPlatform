"""Порт почтового ящика отдела (spec 0100 §3, ADR-030 п. 3, ADR-007).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` здесь, адаптеры —
`integrations/mailbox/` (Fake обязателен), общий контрактный набор тестов
(`tests/test_mailbox_port.py`), адаптер в порт кладёт только composition root
(`set_mailbox`), выбор — `MAILBOX_BACKEND`.

Ящик — общий ящик отдела (адрес из конфига отеля), а не личный ящик сотрудника. Порт его
только читает: письма не удаляются и не помечаются прочитанными. Отправка — ответ в цепочку
или новое письмо от адреса ящика; `Message-ID` письма задаём мы из ключа повтора
(`build_message_id`), и по нему адаптер узнаёт письмо в «Отправленных»: повтор с тем же
ключом второго письма не шлёт (P-8).

Письмо и пачка проверяют себя при создании: адаптер не отдаст ядру наивное время или
адрес без «@».
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

# Длины — колонки `sales_messages` и `sales_mailbox_state` (spec 0098 §3).
MAX_CURSOR_LENGTH: Final = 255
MAX_MESSAGE_ID_LENGTH: Final = 512
MAX_ADDRESS_LENGTH: Final = 254
MAX_ADDRESSES: Final = 50
MAX_SUBJECT_LENGTH: Final = 1000
MAX_TEXT_LENGTH: Final = 200_000
MAX_ATTACHMENTS: Final = 20


class SendOutcome(enum.StrEnum):
    """Исход отправки (spec 0100 §3).

    `failed` — сервер отказал, письма нет: повтор безопасен. `unknown` — связь оборвалась
    после передачи письма, а в «Отправленных» его не нашли (или папка недоступна): письмо
    могло уйти, второй раз его отправляет только человек.
    """

    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


def normalize_address(value: str) -> str:
    """Адрес — без пробелов по краям и в нижнем регистре; без «@» или длиннее колонки —
    `ValueError`."""
    address = value.strip().lower()
    local, at, domain = address.partition("@")
    if not at or not local or not domain or "@" in domain or len(address) > MAX_ADDRESS_LENGTH:
        raise ValueError("mail address must look like name@domain")
    if any(char.isspace() for char in address):
        raise ValueError("mail address must not contain spaces")
    return address


def build_message_id(idempotency_key: str, mailbox: str) -> str:
    """`Message-ID` письма из ключа повтора: `<{ключ}@{домен ящика}>` (spec 0100 §3)."""
    key = idempotency_key.strip()
    if not key or any(char.isspace() or char in "<>@" for char in key):
        raise ValueError("idempotency key must be a non-empty token without spaces, <, > or @")
    domain = normalize_address(mailbox).partition("@")[2]
    return f"<{key}@{domain}>"


def _require_message_id(value: str, *, name: str) -> None:
    if not value or value != value.strip() or len(value) > MAX_MESSAGE_ID_LENGTH:
        raise ValueError(f"{name} must be 1..{MAX_MESSAGE_ID_LENGTH} characters without spaces")


def _require_addresses(values: tuple[str, ...], *, name: str) -> None:
    if len(values) > MAX_ADDRESSES:
        raise ValueError(f"{name}: at most {MAX_ADDRESSES} addresses")
    for value in values:
        if normalize_address(value) != value:
            raise ValueError(f"{name} must hold normalized addresses (normalize_address)")


def _require_utc(value: datetime, *, name: str) -> None:
    if value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be an aware UTC datetime")


def _require_text(subject: str, text: str) -> None:
    if len(subject) > MAX_SUBJECT_LENGTH:
        raise ValueError(f"subject: at most {MAX_SUBJECT_LENGTH} characters")
    if len(text) > MAX_TEXT_LENGTH:
        raise ValueError(f"text: at most {MAX_TEXT_LENGTH} characters")


@dataclass(frozen=True)
class MailAttachment:
    """Вложение как пришло: имя файла, тип из письма и байты. Проверяет тип и антивирус
    не порт, а `platform/files.store_upload` (spec 0075)."""

    filename: str
    content_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class IncomingMail:
    """Письмо из ящика: идентификатор и цепочка, адреса, тема, текст, вложения, время (UTC)."""

    message_id: str
    from_address: str
    to_addresses: tuple[str, ...]
    subject: str
    text: str
    received_at: datetime
    cc_addresses: tuple[str, ...] = ()
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()
    attachments: tuple[MailAttachment, ...] = ()

    def __post_init__(self) -> None:
        _require_message_id(self.message_id, name="message_id")
        if self.in_reply_to is not None:
            _require_message_id(self.in_reply_to, name="in_reply_to")
        for reference in self.references:
            _require_message_id(reference, name="references")
        _require_addresses((self.from_address,), name="from_address")
        _require_addresses(self.to_addresses, name="to_addresses")
        _require_addresses(self.cc_addresses, name="cc_addresses")
        _require_text(self.subject, self.text)
        _require_utc(self.received_at, name="received_at")
        if len(self.attachments) > MAX_ATTACHMENTS:
            raise ValueError(f"at most {MAX_ATTACHMENTS} attachments")

    @property
    def thread_ids(self) -> tuple[str, ...]:
        """Письма, на которые это отвечает: `In-Reply-To` и `References` без повторов."""
        ids = (self.in_reply_to, *self.references) if self.in_reply_to else self.references
        return tuple(dict.fromkeys(ids))


@dataclass(frozen=True)
class MailBatch:
    """Письма после курсора и курсор, с которого спросить в следующий раз.

    Курсор — непрозрачная строка адаптера: ядро его хранит и возвращает, но не читает.
    """

    messages: tuple[IncomingMail, ...]
    cursor: str | None

    def __post_init__(self) -> None:
        if self.cursor is not None and not 0 < len(self.cursor) <= MAX_CURSOR_LENGTH:
            raise ValueError(f"cursor must be 1..{MAX_CURSOR_LENGTH} characters")


@dataclass(frozen=True)
class OutgoingMail:
    """Письмо к отправке от адреса ящика. Ответ в цепочку — `in_reply_to` и `references`;
    без них — новое письмо. `list_unsubscribe` — адрес одношаговой отписки (письмо гостю
    до заезда, spec 0101 §6); у писем отдела продаж его нет."""

    to_addresses: tuple[str, ...]
    subject: str
    text: str
    cc_addresses: tuple[str, ...] = ()
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()
    attachments: tuple[MailAttachment, ...] = ()
    list_unsubscribe: str | None = None

    def __post_init__(self) -> None:
        if not self.to_addresses:
            raise ValueError("at least one recipient is required")
        _require_addresses(self.to_addresses, name="to_addresses")
        _require_addresses(self.cc_addresses, name="cc_addresses")
        if self.in_reply_to is not None:
            _require_message_id(self.in_reply_to, name="in_reply_to")
        for reference in self.references:
            _require_message_id(reference, name="references")
        _require_text(self.subject, self.text)
        if len(self.attachments) > MAX_ATTACHMENTS:
            raise ValueError(f"at most {MAX_ATTACHMENTS} attachments")


@dataclass(frozen=True)
class SentMail:
    """Итог `send_message`: идентификатор письма, исход и когда ушло (у `sent`)."""

    message_id: str
    outcome: SendOutcome
    sent_at: datetime | None = None

    def __post_init__(self) -> None:
        _require_message_id(self.message_id, name="message_id")
        if (self.outcome is SendOutcome.SENT) != (self.sent_at is not None):
            raise ValueError("sent_at is set exactly for the sent outcome")
        if self.sent_at is not None:
            _require_utc(self.sent_at, name="sent_at")


class UnknownCursorError(ValueError):
    """Адаптер не выдавал этот курсор: ящик сменили или адаптер заменили. Ядро читает
    ящик с начала: повторы писем мимо по `Message-ID` (P-8)."""


class MailboxUnavailableError(RuntimeError):
    """Ящик не отвечает или не пускает: пачки нет. Текст — класс причины, без писем."""


class MailboxNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


class MailboxPort(Protocol):
    """Общий ящик отдела.

    Контракт (общие тесты — `tests/test_mailbox_port.py`):
    - `fetch_messages` — письма ящика после `cursor` (`None` — с начала) и новый курсор;
      повтор с тем же курсором — та же пачка (P-8), и новые письма, если успели прийти;
      нового нет — пустая пачка; курсор, которого адаптер не выдавал, — `UnknownCursorError`;
      ящик не отвечает — `MailboxUnavailableError`. Чтение ящик не меняет;
    - `send_message` — письмо с `Message-ID` из `build_message_id(idempotency_key, mailbox)`;
      письмо с этим идентификатором уже есть в «Отправленных» — второго нет, исход `sent`;
      сервер отказал — `failed`, письма нет; связь оборвалась после передачи — поиск
      в «Отправленных»: нашёл — `sent`, иначе `unknown`;
    - ящики и отели независимы: письма одного не видны другому;
    - `check` — health адаптера (§8 правило 1): `True`, если ящик отвечает.
    """

    backend: str

    async def fetch_messages(
        self, tenant_id: uuid.UUID, mailbox: str, *, cursor: str | None
    ) -> MailBatch: ...

    async def send_message(
        self, tenant_id: uuid.UUID, mailbox: str, message: OutgoingMail, *, idempotency_key: str
    ) -> SentMail: ...

    async def check(self) -> bool: ...


_mailbox: MailboxPort | None = None


def set_mailbox(mailbox: MailboxPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _mailbox
    _mailbox = mailbox


def get_mailbox() -> MailboxPort:
    """Адаптер процесса; не положен — `MailboxNotConfiguredError`."""
    if _mailbox is None:
        raise MailboxNotConfiguredError(
            "mailbox is not configured: composition root must call set_mailbox()"
        )
    return _mailbox


def mailbox_or_none() -> MailboxPort | None:
    """То же без исключения — для тестов, возвращающих прежний адаптер на место."""
    return _mailbox
