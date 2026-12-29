"""Контрактные тесты порта почтового ящика (R-7, ADR-007, spec 0100 §3, §12).

Канон — `tests/test_file_storage_port.py`: один набор на ВСЕ адаптеры порта. Порт только
читает ящик, поэтому у адаптера в `ADAPTERS` есть способ «прислать письмо» и задать сбой
отправки — у Fake это `deliver`, `reject_next_send`, `break_next_send`, у живых — их
симулятор сервера. Новый адаптер — строкой в `ADAPTERS`.

`imap_smtp` — настоящий адаптер против почтового сервера `tests/mail_server_sim.py` на TLS
и таблицы ящиков во временной базе: у каждого отеля, с которым говорит тест, ящик заведён
(`_ImapSmtpHarness.ensure`), как его завёл бы суперадмин командой.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from hospitality.integrations.mailbox import (
    FakeMailboxAdapter,
    ImapSmtpMailboxAdapter,
    build_mailbox,
)
from hospitality.shared.config import Settings
from hospitality.shared.ports.mailbox import (
    IncomingMail,
    MailBatch,
    MailboxPort,
    MailboxUnavailableError,
    OutgoingMail,
    SendOutcome,
    SentMail,
    UnknownCursorError,
    build_message_id,
    normalize_address,
)
from tests.mail_server_sim import MailServerSim, client_context
from tests.mailbox_harness import (
    letter_bytes,
    outgoing_from_bytes,
    provision_mailbox,
    sim_username,
)

MAILBOX = "Sales@Hotel.example"
OTHER_MAILBOX = "banquet@hotel.example"
CLIENT = "client@company.example"


@dataclass(frozen=True)
class Server:
    port: MailboxPort
    deliver: Callable[[uuid.UUID, str, IncomingMail], None]
    sent: Callable[[uuid.UUID, str], dict[str, OutgoingMail]]
    reject_next: Callable[[uuid.UUID, str], None]
    break_next: Callable[..., None]
    set_available: Callable[[bool], None]


def _fake(request: pytest.FixtureRequest) -> Server:
    adapter = FakeMailboxAdapter(batch_size=2)
    return Server(
        port=adapter,
        deliver=adapter.deliver,
        sent=adapter.sent,
        reject_next=adapter.reject_next_send,
        break_next=adapter.break_next_send,
        set_available=adapter.set_available,
    )


PROBE_HOTEL = uuid.UUID("00000000-0000-4000-8000-00000000c0de")


class _ImapSmtpHarness:
    """Ящики отелей на симуляторе; строка `mailbox_accounts` — при первом вызове порта."""

    def __init__(self, sim: MailServerSim) -> None:
        self.sim = sim
        self.adapter = ImapSmtpMailboxAdapter(ssl_context=client_context(), timeout=5, batch_size=2)
        self._provisioned: set[tuple[uuid.UUID, str]] = set()

    def box(self, tenant_id: uuid.UUID, mailbox: str):  # type: ignore[no-untyped-def]
        username = sim_username(tenant_id, mailbox)
        return self.sim.boxes.get(username) or self.sim.add_box(username, "s3cret-" + username)

    async def ensure(self, tenant_id: uuid.UUID, mailbox: str) -> None:
        key = (tenant_id, normalize_address(mailbox))
        if key not in self._provisioned:
            self.box(tenant_id, mailbox)
            await provision_mailbox(self.sim, tenant_id, mailbox, save_to_sent=False)
            self._provisioned.add(key)

    def deliver(self, tenant_id: uuid.UUID, mailbox: str, mail: IncomingMail) -> None:
        self.box(tenant_id, mailbox).inbox.add(letter_bytes(mail), mail.received_at)

    def sent(self, tenant_id: uuid.UUID, mailbox: str) -> dict[str, OutgoingMail]:
        letters = [outgoing_from_bytes(raw) for raw in self.box(tenant_id, mailbox).received]
        # Словарь склеил бы два письма с одним `Message-ID`: второе письмо клиенту — провал.
        assert len({message_id for message_id, _ in letters}) == len(letters), "sent twice"
        return dict(letters)

    def reject_next(self, tenant_id: uuid.UUID, mailbox: str) -> None:
        self.box(tenant_id, mailbox).reject_next = True

    def break_next(
        self,
        tenant_id: uuid.UUID,
        mailbox: str,
        *,
        delivered: bool,
        sent_folder_readable: bool = True,
    ) -> None:
        self.box(tenant_id, mailbox).break_next = (delivered, sent_folder_readable)

    def set_available(self, available: bool) -> None:
        self.sim.available = available


class _ProvisionedPort:
    """Порт `imap_smtp` с заведёнными ящиками: каждый вызов — к настоящему адаптеру."""

    backend = "imap_smtp"

    def __init__(self, harness: _ImapSmtpHarness) -> None:
        self._harness = harness

    async def fetch_messages(
        self, tenant_id: uuid.UUID, mailbox: str, *, cursor: str | None
    ) -> MailBatch:
        await self._harness.ensure(tenant_id, mailbox)
        return await self._harness.adapter.fetch_messages(tenant_id, mailbox, cursor=cursor)

    async def send_message(
        self, tenant_id: uuid.UUID, mailbox: str, message: OutgoingMail, *, idempotency_key: str
    ) -> SentMail:
        await self._harness.ensure(tenant_id, mailbox)
        return await self._harness.adapter.send_message(
            tenant_id, mailbox, message, idempotency_key=idempotency_key
        )

    async def check(self) -> bool:
        await self._harness.ensure(PROBE_HOTEL, MAILBOX)
        return await self._harness.adapter.check()


def _imap_smtp(request: pytest.FixtureRequest) -> Server:
    request.getfixturevalue("canonical_database")
    request.getfixturevalue("fake_file_storage")  # ключ шифрования пароля ящика
    harness = _ImapSmtpHarness(request.getfixturevalue("mail_sim"))
    return Server(
        port=_ProvisionedPort(harness),
        deliver=harness.deliver,
        sent=harness.sent,
        reject_next=harness.reject_next,
        break_next=harness.break_next,
        set_available=harness.set_available,
    )


ADAPTERS: dict[str, Callable[[pytest.FixtureRequest], Server]] = {
    "fake": _fake,
    "imap_smtp": _imap_smtp,
}


@pytest.fixture
async def mail_sim() -> AsyncIterator[MailServerSim]:
    sim = await MailServerSim().start()
    try:
        yield sim
    finally:
        await sim.stop()


@pytest.fixture(params=sorted(ADAPTERS))
def server(request: pytest.FixtureRequest) -> Server:
    return ADAPTERS[request.param](request)


def letter(number: int, **fields: object) -> IncomingMail:
    values: dict[str, object] = {
        "message_id": f"<m{number}@company.example>",
        "from_address": CLIENT,
        "to_addresses": (normalize_address(MAILBOX),),
        "subject": f"Группа {number}",
        "text": "Нужно 20 номеров",
        "received_at": datetime(2026, 12, 18, 9, number, tzinfo=UTC),
    }
    values.update(fields)
    return IncomingMail(**values)  # type: ignore[arg-type]


def reply() -> OutgoingMail:
    return OutgoingMail(
        to_addresses=(CLIENT,),
        subject="Re: Группа",
        text="Ответ отдела",
        in_reply_to="<m1@company.example>",
        references=("<m1@company.example>",),
    )


async def test_cursor_pages_through_the_mailbox_and_repeat_gives_the_same_batch(
    server: Server,
) -> None:
    tenant = uuid.uuid4()
    for number in range(1, 4):
        server.deliver(tenant, MAILBOX, letter(number))

    first = await server.port.fetch_messages(tenant, MAILBOX, cursor=None)
    again = await server.port.fetch_messages(tenant, MAILBOX, cursor=None)
    rest = await server.port.fetch_messages(tenant, MAILBOX, cursor=first.cursor)
    empty = await server.port.fetch_messages(tenant, MAILBOX, cursor=rest.cursor)

    assert [m.message_id for m in first.messages] == [
        "<m1@company.example>",
        "<m2@company.example>",
    ]
    assert again == first
    assert [m.message_id for m in rest.messages] == ["<m3@company.example>"]
    assert empty.messages == ()
    assert empty.cursor == rest.cursor


async def test_reading_does_not_change_the_mailbox(server: Server) -> None:
    tenant = uuid.uuid4()
    server.deliver(tenant, MAILBOX, letter(1))
    batch = await server.port.fetch_messages(tenant, MAILBOX, cursor=None)
    await server.port.fetch_messages(tenant, MAILBOX, cursor=batch.cursor)

    assert (await server.port.fetch_messages(tenant, MAILBOX, cursor=None)).messages == (
        batch.messages
    )


async def test_new_letters_arrive_after_the_saved_cursor(server: Server) -> None:
    tenant = uuid.uuid4()
    server.deliver(tenant, MAILBOX, letter(1))
    batch = await server.port.fetch_messages(tenant, MAILBOX, cursor=None)
    server.deliver(tenant, MAILBOX, letter(2))

    later = await server.port.fetch_messages(tenant, MAILBOX, cursor=batch.cursor)
    assert [m.message_id for m in later.messages] == ["<m2@company.example>"]


async def test_unknown_cursor_is_refused(server: Server) -> None:
    with pytest.raises(UnknownCursorError):
        await server.port.fetch_messages(uuid.uuid4(), MAILBOX, cursor="999")


async def test_hotels_and_mailboxes_are_isolated(server: Server) -> None:
    tenant, other = uuid.uuid4(), uuid.uuid4()
    server.deliver(tenant, MAILBOX, letter(1))

    assert (await server.port.fetch_messages(other, MAILBOX, cursor=None)).messages == ()
    assert (await server.port.fetch_messages(tenant, OTHER_MAILBOX, cursor=None)).messages == ()
    await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")
    assert server.sent(other, MAILBOX) == {}


async def test_send_uses_message_id_from_the_idempotency_key(server: Server) -> None:
    tenant = uuid.uuid4()
    result = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")

    assert result.outcome is SendOutcome.SENT
    assert result.message_id == build_message_id("k1", MAILBOX) == "<k1@hotel.example>"
    assert list(server.sent(tenant, MAILBOX)) == [result.message_id]


async def test_repeat_with_the_same_key_sends_no_second_letter(server: Server) -> None:
    tenant = uuid.uuid4()
    first = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")
    second = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")

    assert second.outcome is SendOutcome.SENT
    assert second.message_id == first.message_id
    assert len(server.sent(tenant, MAILBOX)) == 1


async def test_rejected_send_leaves_no_letter_and_retry_sends_one(server: Server) -> None:
    tenant = uuid.uuid4()
    server.reject_next(tenant, MAILBOX)
    failed = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")
    assert failed.outcome is SendOutcome.FAILED
    assert failed.sent_at is None
    assert server.sent(tenant, MAILBOX) == {}

    retried = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")
    assert retried.outcome is SendOutcome.SENT
    assert len(server.sent(tenant, MAILBOX)) == 1


async def test_broken_link_after_delivery_is_found_in_sent(server: Server) -> None:
    tenant = uuid.uuid4()
    server.break_next(tenant, MAILBOX, delivered=True)
    result = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")

    assert result.outcome is SendOutcome.SENT
    assert len(server.sent(tenant, MAILBOX)) == 1


@pytest.mark.parametrize(("delivered", "readable", "letters"), [(False, True, 0), (True, False, 1)])
async def test_broken_link_not_found_in_sent_is_unknown(
    server: Server, delivered: bool, readable: bool, letters: int
) -> None:
    tenant = uuid.uuid4()
    server.break_next(tenant, MAILBOX, delivered=delivered, sent_folder_readable=readable)
    result = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")
    assert result.outcome is SendOutcome.UNKNOWN
    assert len(server.sent(tenant, MAILBOX)) == letters

    # «Отправить снова» тем же ключом: ушедшее письмо не задваивается, не ушедшее уходит.
    again = await server.port.send_message(tenant, MAILBOX, reply(), idempotency_key="k1")
    assert again.outcome is SendOutcome.SENT
    assert len(server.sent(tenant, MAILBOX)) == 1


async def test_unavailable_mailbox_raises_and_fails_health(server: Server) -> None:
    assert await server.port.check() is True
    server.set_available(False)

    assert await server.port.check() is False
    with pytest.raises(MailboxUnavailableError):
        await server.port.fetch_messages(uuid.uuid4(), MAILBOX, cursor=None)
    result = await server.port.send_message(uuid.uuid4(), MAILBOX, reply(), idempotency_key="k")
    assert result.outcome is SendOutcome.FAILED


def test_letter_rejects_naive_time_and_bad_address() -> None:
    with pytest.raises(ValueError, match="UTC"):
        letter(1, received_at=datetime(2026, 12, 18, 9, 0))  # noqa: DTZ001 — наивное нарочно
    with pytest.raises(ValueError, match="UTC"):
        letter(1, received_at=datetime(2026, 12, 18, 9, 0, tzinfo=timezone(timedelta(hours=5))))
    with pytest.raises(ValueError, match="normalized"):
        letter(1, from_address="Client@Company.example")
    with pytest.raises(ValueError, match="name@domain"):
        normalize_address("not an address")
    with pytest.raises(ValueError, match="recipient"):
        OutgoingMail(to_addresses=(), subject="", text="")


def test_thread_ids_join_reply_to_and_references_without_repeats() -> None:
    mail = letter(
        2, in_reply_to="<m1@company.example>", references=("<m0@x>", "<m1@company.example>")
    )
    assert mail.thread_ids == ("<m1@company.example>", "<m0@x>")


def test_message_id_key_must_be_a_token() -> None:
    with pytest.raises(ValueError, match="token"):
        build_message_id("a b", MAILBOX)


def test_build_mailbox_follows_the_setting() -> None:
    assert isinstance(build_mailbox(Settings(mailbox_backend="fake")), FakeMailboxAdapter)
    live = build_mailbox(Settings(mailbox_backend="imap_smtp"))
    assert isinstance(live, ImapSmtpMailboxAdapter)
