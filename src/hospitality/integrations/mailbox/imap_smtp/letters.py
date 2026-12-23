"""Письмо RFC 5322 ↔ письмо порта (spec 0100 §3, #1523): разбор входящего и сборка исходящего.

Разбор не угадывает: адрес, который не разобрать, отбрасывается; письмо без годного адреса
отправителя — `None` (ERR-MAILBOX-003): ответить на него нельзя, в ящике отеля оно остаётся.
Текст — часть `text/plain`, а нет её — `text/html` без разметки; длинное обрезается до
пределов порта. `Message-ID` нет или он негоден — свой из SHA-256 байтов письма: повтор
того же письма даёт тот же идентификатор (P-8).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses
from html.parser import HTMLParser
from typing import Final

from hospitality.shared.ports.mailbox import (
    MAX_ADDRESSES,
    MAX_ATTACHMENTS,
    MAX_MESSAGE_ID_LENGTH,
    MAX_SUBJECT_LENGTH,
    MAX_TEXT_LENGTH,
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
_MAX_REFERENCES: Final = 50
_MESSAGE_ID: Final = re.compile(r"<[^<>\s]+>")
_SYNTHETIC_DOMAIN: Final = "no-message-id.invalid"
_BLOCK_TAGS: Final = frozenset({"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table"})


class _HtmlText(HTMLParser):
    """Текст письма из HTML: разметка, стили и скрипты — мимо, блоки — с новой строки."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def parse_letter(raw: bytes, received_at: datetime) -> IncomingMail | None:
    """Письмо из байтов ящика; без годного отправителя — `None`."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    senders = _addresses(message.get_all("from", []))
    if not senders:
        return None
    return _letter(
        message,
        raw,
        received_at,
        from_address=senders[0],
        text=_text(message),
        attachments=_attachments(message),
    )


def parse_large_letter(header: bytes, received_at: datetime) -> IncomingMail | None:
    """Письмо больше `MAX_LETTER_BYTES` — по заголовкам; текст — пометка, вложений нет."""
    message = BytesParser(policy=policy.default).parsebytes(header, headersonly=True)
    senders = _addresses(message.get_all("from", []))
    if not senders:
        return None
    return _letter(
        message, header, received_at, from_address=senders[0], text=TOO_LARGE_TEXT, attachments=()
    )


def _letter(
    message: Message,
    raw: bytes,
    received_at: datetime,
    *,
    from_address: str,
    text: str,
    attachments: tuple[MailAttachment, ...],
) -> IncomingMail:
    in_reply_to = _message_ids(message.get_all("in-reply-to", []))
    return IncomingMail(
        message_id=_own_id(message.get("message-id"), raw),
        from_address=from_address,
        to_addresses=tuple(_addresses(message.get_all("to", [])))[:MAX_ADDRESSES],
        cc_addresses=tuple(_addresses(message.get_all("cc", [])))[:MAX_ADDRESSES],
        subject=" ".join(str(message.get("subject", "")).split())[:MAX_SUBJECT_LENGTH],
        text=text[:MAX_TEXT_LENGTH],
        received_at=received_at.astimezone(UTC),
        in_reply_to=in_reply_to[0] if in_reply_to else None,
        references=tuple(_message_ids(message.get_all("references", [])))[-_MAX_REFERENCES:],
        attachments=attachments,
    )


def _own_id(value: object, raw: bytes) -> str:
    found = _message_ids([value] if value is not None else [])
    if found:
        return found[0]
    return f"<{hashlib.sha256(raw).hexdigest()[:40]}@{_SYNTHETIC_DOMAIN}>"


def _message_ids(values: Iterable[object]) -> list[str]:
    ids = (match for value in values for match in _MESSAGE_ID.findall(str(value)))
    return list(dict.fromkeys(item for item in ids if len(item) <= MAX_MESSAGE_ID_LENGTH))


def _addresses(values: Iterable[object]) -> list[str]:
    found: list[str] = []
    for _, address in getaddresses([str(value) for value in values]):
        try:
            found.append(normalize_address(address))
        except ValueError:
            continue
    return list(dict.fromkeys(found))


def _text(message: EmailMessage) -> str:
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    try:
        content = body.get_content()
    except (LookupError, ValueError):
        payload = body.get_payload(decode=True)
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    if not isinstance(content, str):
        return ""
    return html_to_text(content) if body.get_content_type() == "text/html" else content.strip()


def _attachments(message: EmailMessage) -> tuple[MailAttachment, ...]:
    found: list[MailAttachment] = []
    for part in message.iter_attachments():
        if len(found) == MAX_ATTACHMENTS:
            break
        if part.get_content_maintype() == "message":
            data = part.as_bytes()
        else:
            payload = part.get_payload(decode=True)
            data = payload if isinstance(payload, bytes) else b""
        found.append(
            MailAttachment(
                filename=part.get_filename() or "attachment",
                content_type=part.get_content_type(),
                data=data,
            )
        )
    return tuple(found)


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
    if mail.in_reply_to:
        letter["In-Reply-To"] = mail.in_reply_to
    if mail.references:
        letter["References"] = " ".join(mail.references)
    if mail.list_unsubscribe:
        letter["List-Unsubscribe"] = f"<{mail.list_unsubscribe}>"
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
    return letter.as_bytes()
