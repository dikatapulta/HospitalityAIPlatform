"""Общее тестов адаптера `imap_smtp` (#1523): ящик отеля на симуляторе и письма байтами."""

from __future__ import annotations

import uuid
from datetime import date
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses

from hospitality.integrations.mailbox.imap_smtp import (
    MailboxAccountSettings,
    MailServer,
    save_account,
)
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.mailbox import IncomingMail, OutgoingMail, normalize_address
from tests.mail_server_sim import HOST, MailServerSim


def sim_username(tenant_id: uuid.UUID, mailbox: str) -> str:
    """Логин ящика на симуляторе: у каждого отеля и адреса — свой."""
    return f"{tenant_id.hex}.{normalize_address(mailbox)}"


async def provision_mailbox(
    sim: MailServerSim,
    tenant_id: uuid.UUID,
    mailbox: str,
    *,
    save_to_sent: bool,
    security: str = "ssl",
    sent_folder: str | None = None,
    read_since: date | None = date(2026, 1, 1),
) -> MailboxAccountSettings:
    """Отель в БД и строка `mailbox_accounts` на ящик симулятора — как завёл бы суперадмин."""
    async with platform_session_scope() as session:
        if await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug=f"hotel-{tenant_id.hex[:8]}", name="Hotel"))
    username = sim_username(tenant_id, mailbox)
    plain = security == "starttls"
    settings = MailboxAccountSettings.model_validate(
        {
            "address": mailbox,
            "imap": {
                "host": HOST,
                "port": sim.imap_plain_port if plain else sim.imap_port,
                "security": security,
            },
            "smtp": {
                "host": HOST,
                "port": sim.smtp_plain_port if plain else sim.smtp_port,
                "security": security,
            },
            "username": username,
            "save_to_sent": save_to_sent,
            "sent_folder": sent_folder,
            "read_since": read_since,
        }
    )
    assert isinstance(settings.imap, MailServer)
    await save_account(tenant_id, settings, sim.boxes[username].password)
    return settings


def letter_bytes(mail: IncomingMail) -> bytes:
    """Письмо порта — байтами, как его хранит почтовый сервер."""
    message = EmailMessage(policy=policy.SMTP)
    message["Message-ID"] = mail.message_id
    message["From"] = mail.from_address
    message["To"] = ", ".join(mail.to_addresses)
    if mail.cc_addresses:
        message["Cc"] = ", ".join(mail.cc_addresses)
    message["Subject"] = mail.subject
    message["Date"] = format_datetime(mail.received_at)
    if mail.in_reply_to:
        message["In-Reply-To"] = mail.in_reply_to
    if mail.references:
        message["References"] = " ".join(mail.references)
    message.set_content(mail.text)
    for attachment in mail.attachments:
        maintype, _, subtype = attachment.content_type.partition("/")
        message.add_attachment(
            attachment.data, maintype=maintype, subtype=subtype, filename=attachment.filename
        )
    return message.as_bytes()


def outgoing_from_bytes(raw: bytes) -> tuple[str, OutgoingMail]:
    """Письмо, принятое сервером SMTP, — обратно в письмо порта с его `Message-ID`."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    body = message.get_body(preferencelist=("plain",))
    text = body.get_content().strip() if body is not None else ""

    def addresses(name: str) -> tuple[str, ...]:
        found = getaddresses([str(value) for value in message.get_all(name, [])])
        return tuple(normalize_address(address) for _, address in found)

    references = str(message.get("references", "")).split()
    return str(message["message-id"]), OutgoingMail(
        to_addresses=addresses("to"),
        cc_addresses=addresses("cc"),
        subject=str(message.get("subject", "")),
        text=text,
        in_reply_to=str(message["in-reply-to"]) if message["in-reply-to"] else None,
        references=tuple(references),
    )
