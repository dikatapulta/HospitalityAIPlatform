"""Письмо RFC 5322 ↔ письмо порта (spec 0100 §3, #1523): разбор входящего и сборка исходящего.

Содержимому входящего письма веры нет — его пишет кто угодно:

- строки для базы проходят `letter_body.clean`, длинное обрезается до пределов порта;
- заголовок длиннее предела читается не весь: разбор адресов в стандартной библиотеке растёт
  квадратом длины. Из повторов одного заголовка читается первый (`_header`): RFC 5322 §3.6
  разрешает один, а разбор сотен занял бы минуты. Письмо, чей разбор занял бы минуты или сотни
  мегабайт (`_MAX_LINES`, `_MAX_MULTIPARTS`, `_MAX_PART_HEADERS`), целиком не разбирается —
  `LetterTooComplexError`;
- письмо, которое не разобрать целиком, приходит по заголовкам со строкой-пометкой
  (`letter_by_headers`).

Адрес, который не разобрать, отбрасывается; письмо без годного адреса отправителя — `None`
(ERR-MAILBOX-003): ответить на него нельзя, в ящике отеля оно остаётся. Текст и вложения —
`letter_body.py`. `Message-ID` нет или он негоден — свой из SHA-256 байтов письма: повтор
того же письма даёт тот же идентификатор (P-8).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses
from typing import Any, Final

from hospitality.integrations.mailbox.imap_smtp.letter_body import clean, read_body
from hospitality.shared.ports.mailbox import (
    MAX_ADDRESSES,
    MAX_MESSAGE_ID_LENGTH,
    MAX_SUBJECT_LENGTH,
    IncomingMail,
    MailAttachment,
    OutgoingMail,
    normalize_address,
)

# Письмо больше — ни текст, ни вложения не скачиваются: только заголовки и строка-пометка.
MAX_LETTER_BYTES: Final = 25 * 1024 * 1024
TOO_LARGE_TEXT: Final = (
    "Письмо больше 25 МБ: текст и вложения не загружены — откройте его в почте отдела."
)
UNREADABLE_TEXT: Final = (
    "Письмо не удалось разобрать: текст и вложения не загружены — откройте его в почте отдела."
)
# 25 МБ вложений в base64 — до 400 тысяч строк; вложенных частей у живых писем — единицы.
_MAX_LINES: Final = 500_000
_MAX_MULTIPARTS: Final = 100
_MAX_PART_HEADERS: Final = 500
_MAX_HEADERS_BYTES: Final = 256 * 1024
_LONG_HEADERS: Final = frozenset({"from", "to", "cc", "subject", "references", "in-reply-to"})
_MAX_LONG_HEADER: Final = 16 * 1024
_MAX_HEADER: Final = 2 * 1024
_MAX_REFERENCES: Final = 50
_MESSAGE_ID: Final = re.compile(r"<[^<>\s]+>")
# Печатный ASCII без `<`, `>` и `@`: `@` в обеих частях дал бы на `<@@@…` квадрат длины, а `re`
# держит GIL до конца поиска — встали бы все полосы воркера, включая срочную.
_BRACKETED_ADDRESS: Final = re.compile(r"<([!-;=?A-~]+@[!-;=?A-~]+)>")
_MULTIPART: Final = re.compile(rb"multipart/", re.IGNORECASE)
_PART_HEADER: Final = re.compile(rb"^content-", re.IGNORECASE | re.MULTILINE)
_SYNTHETIC_DOMAIN: Final = "no-message-id.invalid"


class LetterTooComplexError(ValueError):
    """Письмо целиком не разбирается: строк или частей больше предела."""


class _InboxPolicy(policy.EmailPolicy):
    """Разбор заголовков стандартной библиотеки, но не длиннее предела."""

    def header_fetch_parse(self, name: str, value: str) -> Any:
        return super().header_fetch_parse(name, _shortened(name.lower(), value))


_POLICY: Final = _InboxPolicy()


def _shortened(name: str, value: str) -> str:
    limit = _MAX_LONG_HEADER if name in _LONG_HEADERS else _MAX_HEADER
    if len(value) <= limit:
        return value
    if name == "references":
        return value[-limit:]  # ближайшие письма цепочки — в конце
    if name in {"to", "cc"}:
        return value[:limit].rpartition(",")[0]  # без адреса, разрезанного пополам
    return value[:limit]


def parse_letter(raw: bytes, received_at: datetime) -> IncomingMail | None:
    """Письмо из байтов ящика; без годного отправителя — `None`."""
    if max(raw.count(b"\n"), raw.count(b"\r")) > _MAX_LINES:
        raise LetterTooComplexError("too many lines")
    if sum(1 for _ in _MULTIPART.finditer(raw)) > _MAX_MULTIPARTS:
        raise LetterTooComplexError("too many nested parts")
    if sum(1 for _ in _PART_HEADER.finditer(raw)) > _MAX_PART_HEADERS:
        raise LetterTooComplexError("too many parts")
    message = _message(raw)
    sender = _sender(message)
    if sender is None:
        return None
    text, attachments = read_body(message)
    return _letter(message, raw, received_at, sender=sender, text=text, attachments=attachments)


def letter_by_headers(raw: bytes, received_at: datetime, text: str) -> IncomingMail | None:
    """Письмо, которое целиком не скачано или не разобрано: заголовки и пометка `text`."""
    message = _message(raw[:_MAX_HEADERS_BYTES], headersonly=True)
    sender = _sender(message)
    if sender is None:
        return None
    return _letter(message, raw, received_at, sender=sender, text=text, attachments=())


def _message(raw: bytes, *, headersonly: bool = False) -> EmailMessage:
    message = BytesParser(policy=_POLICY).parsebytes(raw, headersonly=headersonly)
    assert isinstance(message, EmailMessage)  # так собирает письмо `EmailPolicy`
    return message


def _letter(
    message: EmailMessage,
    raw: bytes,
    received_at: datetime,
    *,
    sender: str,
    text: str,
    attachments: tuple[MailAttachment, ...],
) -> IncomingMail:
    own_ids = _message_ids(message, "message-id")
    in_reply_to = _message_ids(message, "in-reply-to")
    return IncomingMail(
        message_id=own_ids[0] if own_ids else _synthetic_id(raw),
        from_address=sender,
        to_addresses=tuple(_addresses(_header(message, "to")))[:MAX_ADDRESSES],
        cc_addresses=tuple(_addresses(_header(message, "cc")))[:MAX_ADDRESSES],
        subject=" ".join(_header(message, "subject").split())[:MAX_SUBJECT_LENGTH],
        text=text,
        received_at=received_at.astimezone(UTC),
        in_reply_to=in_reply_to[0] if in_reply_to else None,
        references=tuple(_message_ids(message, "references"))[-_MAX_REFERENCES:],
        attachments=attachments,
    )


def _header(message: EmailMessage, name: str) -> str:
    """Первое значение заголовка — `get` разбирает только его, `get_all` разобрал бы все повторы.
    Заголовка нет или стандартная библиотека на нём падает — пустая строка."""
    try:
        return clean(str(message.get(name, "")))
    except Exception:
        return ""


def _synthetic_id(raw: bytes) -> str:
    return f"<{hashlib.sha256(raw).hexdigest()[:40]}@{_SYNTHETIC_DOMAIN}>"


def _message_ids(message: EmailMessage, name: str) -> list[str]:
    ids = _MESSAGE_ID.findall(_header(message, name))
    return list(dict.fromkeys(item for item in ids if len(item) <= MAX_MESSAGE_ID_LENGTH))


def _sender(message: EmailMessage) -> str | None:
    if found := _addresses(_header(message, "from")):
        return found[0]
    # `From` с незакрытой скобкой или кавычкой: адрес берётся, только если он в нём один.
    values = (str(value) for name, value in message.raw_items() if name.lower() == "from")
    guessed = _normalized(_BRACKETED_ADDRESS.findall(next(values, "")[:_MAX_LONG_HEADER]))
    return guessed[0] if len(guessed) == 1 else None


def _addresses(value: str) -> list[str]:
    return _normalized(
        address for _, address in getaddresses([value]) if not set("<>") & set(address)
    )


def _normalized(values: Iterable[str]) -> list[str]:
    found: list[str] = []
    for value in values:
        try:
            found.append(normalize_address(value))
        except ValueError:
            continue
    return list(dict.fromkeys(found))


def build_letter(mailbox: str, message_id: str, mail: OutgoingMail, now: datetime) -> bytes:
    """Байты письма к отправке: от адреса ящика, `Message-ID` — наш, цепочка — из письма."""
    # 7bit: текст и вложения — base64 или quoted-printable, письмо не требует от сервера 8BITMIME.
    letter = EmailMessage(policy=policy.SMTP.clone(cte_type="7bit"))
    letter["From"] = mailbox
    letter["To"] = ", ".join(mail.to_addresses)
    if mail.cc_addresses:
        letter["Cc"] = ", ".join(mail.cc_addresses)
    letter["Subject"] = mail.subject
    letter["Date"] = format_datetime(now.astimezone(UTC))
    letter["Message-ID"] = message_id
    head = _verbatim("In-Reply-To", [mail.in_reply_to] if mail.in_reply_to else [])
    head += _verbatim("References", mail.references)
    if mail.list_unsubscribe:
        head += _verbatim("List-Unsubscribe", [f"<{mail.list_unsubscribe}>"])
        if mail.list_unsubscribe.startswith("https://"):
            letter["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    letter.set_content(mail.text, charset="utf-8")
    for attachment in mail.attachments:
        maintype, _, subtype = attachment.content_type.partition("/")
        letter.add_attachment(
            attachment.data,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=attachment.filename,
        )
    return head + letter.as_bytes()


def _verbatim(name: str, tokens: Iterable[str]) -> bytes:
    """Заголовок из `<…>` как есть, по одному на строку: `EmailMessage` значение длиннее строки
    кодирует (`=?utf-8?q?…?=`), и почта клиента цепочку по нему не узнаёт."""
    good = [
        token
        for token in tokens
        if _MESSAGE_ID.fullmatch(token) and token.isascii() and token.isprintable()
    ]
    return f"{name}: {'\r\n '.join(good)}\r\n".encode() if good else b""
