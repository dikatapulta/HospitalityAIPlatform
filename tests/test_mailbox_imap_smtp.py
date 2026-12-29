"""Адаптер `imap_smtp` сверх контракта порта (spec 0100 §3, §12, #1523).

Против почтового сервера `tests/mail_server_sim.py` на TLS и таблицы ящиков во временной
базе: ящик не меняется чтением, STARTTLS, копия в «Отправленные», поиск папки по имени,
пауза после сбоев, отказ получателю, чужой сертификат, пароль ящика шифртекстом.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from hospitality.integrations.mailbox.imap_smtp import (
    ImapSmtpMailboxAdapter,
    list_accounts,
    load_account,
    remove_account,
)
from hospitality.integrations.mailbox.imap_smtp import adapter as adapter_module
from hospitality.integrations.mailbox.imap_smtp import imap as imap_module
from hospitality.integrations.mailbox.imap_smtp.letters import TOO_LARGE_TEXT
from hospitality.integrations.mailbox.imap_smtp.models import MailboxAccount
from hospitality.shared.db import session_scope
from hospitality.shared.ports.mailbox import (
    MailboxUnavailableError,
    OutgoingMail,
    SendOutcome,
    UnknownCursorError,
)
from hospitality.shared.tenancy import tenant_context
from tests.mail_server_sim import Box, MailServerSim, client_context
from tests.mailbox_harness import provision_mailbox, sim_username

MAILBOX = "sales@hotel.example"
WHEN = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

pytestmark = pytest.mark.usefixtures("canonical_database", "fake_file_storage")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def sim() -> AsyncIterator[MailServerSim]:
    server = await MailServerSim().start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def adapter(clock: _Clock) -> ImapSmtpMailboxAdapter:
    return ImapSmtpMailboxAdapter(ssl_context=client_context(), timeout=5, clock=clock)


async def _hotel(sim: MailServerSim, **options: object) -> tuple[uuid.UUID, Box]:
    tenant_id = uuid.uuid4()
    sent = options.pop("sent_name", "Sent")
    flag = options.pop("sent_flag", True)
    auto = options.pop("auto_save_sent", True)
    box = sim.add_box(
        sim_username(tenant_id, MAILBOX),
        "s3cret",
        sent_name=str(sent),
        sent_flag=bool(flag),
        auto_save_sent=bool(auto),
    )
    options.setdefault("save_to_sent", False)
    await provision_mailbox(sim, tenant_id, MAILBOX, **options)  # type: ignore[arg-type]
    return tenant_id, box


def _raw(*headers: str, body: str = "Нужно 20 номеров", content_type: str = "text/plain") -> bytes:
    head = "\r\n".join(
        [*headers, "MIME-Version: 1.0", f'Content-Type: {content_type}; charset="utf-8"']
    )
    return (head + "\r\n\r\n" + body + "\r\n").encode()


def _reply(**fields: object) -> OutgoingMail:
    values: dict[str, object] = {
        "to_addresses": ("client@company.example",),
        "subject": "Re: Группа",
        "text": "Ответ отдела",
    }
    values.update(fields)
    return OutgoingMail(**values)  # type: ignore[arg-type]


async def test_reading_never_marks_deletes_or_moves_letters(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim)
    box.inbox.add(_raw("From: a@company.example", "Message-ID: <a@x>"), WHEN)
    box.inbox.add(_raw("From: b@company.example", "Message-ID: <b@x>"), WHEN, {"\\Flagged"})

    first = await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)
    await adapter.fetch_messages(tenant_id, MAILBOX, cursor=first.cursor)

    assert [m.message_id for m in first.messages] == ["<a@x>", "<b@x>"]
    assert [letter.flags for letter in box.inbox.letters] == [set(), {"\\Flagged"}]
    assert len(box.inbox.letters) == 2
    verbs = {command.split()[0].upper() for command in box.commands}
    assert verbs <= {"EXAMINE", "UID", "LOGOUT", "CAPABILITY"}
    assert not any("PEEK" not in c.upper() and "BODY[" in c.upper() for c in box.commands)


async def test_letter_fields_come_from_the_headers(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim)
    box.inbox.add(
        _raw(
            "From: =?utf-8?b?0JDQudCz0LXRgNC40Lw=?= <Aigerim@Company.example>",
            "To: Sales <SALES@hotel.example>, broken-address",
            "Cc: boss@company.example",
            "Subject: =?utf-8?b?0JPRgNGD0L/Qv9Cw?= на\r\n конференцию",
            "Message-ID: <m2@company.example>",
            "In-Reply-To: <k1@hotel.example>",
            "References: <m0@company.example> <k1@hotel.example>",
            body="<html><style>p{}</style><p>Нужно&nbsp;20 номеров</p><p>Спасибо</p></html>",
            content_type="text/html",
        ),
        WHEN,
    )
    (mail,) = (await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages

    assert mail.from_address == "aigerim@company.example"
    assert mail.to_addresses == ("sales@hotel.example",)
    assert mail.cc_addresses == ("boss@company.example",)
    assert mail.subject == "Группа на конференцию"
    assert mail.text == "Нужно 20 номеров\nСпасибо"
    assert mail.in_reply_to == "<k1@hotel.example>"
    assert mail.thread_ids == ("<k1@hotel.example>", "<m0@company.example>")
    assert mail.received_at == WHEN


async def test_attachments_and_letter_without_message_id(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim)
    boundary = "b1"
    body = (
        f"--{boundary}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nПрограмма во вложении\r\n"
        f"--{boundary}\r\nContent-Type: application/pdf\r\n"
        'Content-Disposition: attachment; filename="programme.pdf"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n"
        f"--{boundary}--"
    )
    raw = (
        "From: client@company.example\r\nMIME-Version: 1.0\r\n"
        f'Content-Type: multipart/mixed; boundary="{boundary}"\r\n\r\n{body}\r\n'
    ).encode()
    box.inbox.add(raw, WHEN)

    first = (await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages[0]
    again = (await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages[0]

    assert first.text == "Программа во вложении"
    assert [(a.filename, a.content_type, a.data) for a in first.attachments] == [
        ("programme.pdf", "application/pdf", b"%PDF-1.4\n")
    ]
    assert first.message_id.endswith("@no-message-id.invalid>")
    assert again.message_id == first.message_id  # повтор того же письма — тот же ключ


async def test_letter_without_sender_is_skipped_and_cursor_moves_on(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim)
    box.inbox.add(_raw("From: not an address", "Message-ID: <bad@x>"), WHEN)
    box.inbox.add(_raw("From: good@company.example", "Message-ID: <good@x>"), WHEN)

    batch = await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)

    assert [m.message_id for m in batch.messages] == ["<good@x>"]
    assert batch.cursor == "7:2"
    assert len(box.inbox.letters) == 2  # пропущенное письмо в ящике отеля осталось


async def test_large_letter_comes_with_headers_only(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imap_module, "MAX_LETTER_BYTES", 100)
    tenant_id, box = await _hotel(sim)
    box.inbox.add(_raw("From: c@company.example", "Subject: Big", body="x" * 500), WHEN)

    (mail,) = (await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages

    assert (mail.subject, mail.text, mail.attachments) == ("Big", TOO_LARGE_TEXT, ())


async def test_cursor_of_a_recreated_mailbox_or_from_the_future_is_not_ours(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim)
    box.inbox.add(_raw("From: c@company.example"), WHEN)
    batch = await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)

    with pytest.raises(UnknownCursorError):
        await adapter.fetch_messages(tenant_id, MAILBOX, cursor="7:50")
    box.inbox.uidvalidity = 8
    with pytest.raises(UnknownCursorError):
        await adapter.fetch_messages(tenant_id, MAILBOX, cursor=batch.cursor)


async def test_starttls_on_both_servers(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim, security="starttls")
    box.inbox.add(_raw("From: c@company.example", "Message-ID: <s@x>"), WHEN)

    batch = await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)
    sent = await adapter.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")

    assert [m.message_id for m in batch.messages] == ["<s@x>"]
    assert sent.outcome is SendOutcome.SENT
    assert len(box.received) == 1


async def test_copy_goes_to_sent_when_the_server_does_not_keep_one(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(
        sim, auto_save_sent=False, save_to_sent=True, sent_name="Отправленные", sent_flag=False
    )
    reply = _reply(in_reply_to="<m1@company.example>", references=("<m1@company.example>",))

    first = await adapter.send_message(tenant_id, MAILBOX, reply, idempotency_key="k1")
    again = await adapter.send_message(tenant_id, MAILBOX, reply, idempotency_key="k1")

    assert first.outcome is again.outcome is SendOutcome.SENT
    assert len(box.received) == 1
    (copy,) = box.sent.letters
    assert copy.flags == {"\\Seen"}
    assert b"Message-ID: <k1@hotel.example>" in copy.data
    assert b"In-Reply-To: <m1@company.example>" in copy.data
    assert b"From: sales@hotel.example" in copy.data


async def test_without_a_sent_folder_nothing_is_sent_but_reading_works(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim, sent_name="Archive", sent_flag=False)
    box.inbox.add(_raw("From: c@company.example"), WHEN)

    result = await adapter.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")

    assert result.outcome is SendOutcome.FAILED
    assert box.received == []
    assert len((await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages) == 1


async def test_refused_recipient_sends_nothing(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim)
    mail = _reply(to_addresses=("client@company.example", "refused@company.example"))

    result = await adapter.send_message(tenant_id, MAILBOX, mail, idempotency_key="k1")

    assert result.outcome is SendOutcome.FAILED
    assert box.received == []


async def test_wrong_password_pauses_the_mailbox_and_success_lifts_it(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter, clock: _Clock
) -> None:
    tenant_id, box = await _hotel(sim)
    good = box.password
    box.password = "changed-by-it"
    for _ in range(adapter_module.FAILURES_BEFORE_PAUSE):
        with pytest.raises(MailboxUnavailableError, match="auth"):
            await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)
    tries = len(box.commands)

    with pytest.raises(MailboxUnavailableError, match="paused"):
        await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)
    paused = await adapter.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")
    assert paused.outcome is SendOutcome.FAILED
    assert await adapter.check() is False
    assert len(box.commands) == tries  # на паузе к серверу не ходим

    box.password = good
    clock.now += adapter_module.FIRST_PAUSE.total_seconds() + 1
    assert (await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages == ()
    assert await adapter.check() is True


async def test_smtp_login_failures_pause_sending_but_not_reading(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter, clock: _Clock
) -> None:
    """Перед каждой отправкой IMAP отвечает — счёт сбоев SMTP это не обнуляет."""
    tenant_id, box = await _hotel(sim)
    box.smtp_refuses_login = True
    for _ in range(adapter_module.FAILURES_BEFORE_PAUSE):
        failed = await adapter.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")
        assert failed.outcome is SendOutcome.FAILED
    box.smtp_refuses_login = False
    tries = len(box.commands)

    paused = await adapter.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")
    assert paused.outcome is SendOutcome.FAILED
    assert len(box.commands) == tries and box.received == []  # на паузе к серверу не ходим
    assert await adapter.check() is False
    assert (await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)).messages == ()

    clock.now += adapter_module.FIRST_PAUSE.total_seconds() + 1
    sent = await adapter.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")
    assert sent.outcome is SendOutcome.SENT
    assert await adapter.check() is True


async def test_unknown_server_certificate_is_refused(sim: MailServerSim) -> None:
    tenant_id, _ = await _hotel(sim)
    strict = ImapSmtpMailboxAdapter(timeout=5)

    with pytest.raises(MailboxUnavailableError, match="tls"):
        await strict.fetch_messages(tenant_id, MAILBOX, cursor=None)
    result = await strict.send_message(tenant_id, MAILBOX, _reply(), idempotency_key="k1")
    assert result.outcome is SendOutcome.FAILED


async def test_mailbox_not_set_up_is_unavailable(adapter: ImapSmtpMailboxAdapter) -> None:
    with pytest.raises(MailboxUnavailableError, match="not_configured"):
        await adapter.fetch_messages(uuid.uuid4(), MAILBOX, cursor=None)
    result = await adapter.send_message(uuid.uuid4(), MAILBOX, _reply(), idempotency_key="k1")
    assert result.outcome is SendOutcome.FAILED


async def test_password_is_stored_encrypted_and_only_for_its_hotel(sim: MailServerSim) -> None:
    tenant_id, box = await _hotel(sim)
    other, _ = await _hotel(sim)

    with tenant_context(tenant_id):
        async with session_scope() as session:
            rows = list(await session.scalars(select(MailboxAccount)))
    assert len(rows) == 1  # строку другого отеля RLS не показывает
    assert box.password.encode() not in rows[0].secret_ciphertext
    account = await load_account(tenant_id, "Sales@Hotel.example")
    assert account is not None and account.password == box.password
    assert box.password not in repr(account)
    assert [item.address for item in await list_accounts(other)] == [MAILBOX]

    assert await remove_account(tenant_id, MAILBOX) is True
    assert await load_account(tenant_id, MAILBOX) is None
    assert await remove_account(tenant_id, MAILBOX) is False
