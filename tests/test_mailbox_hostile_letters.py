"""Почта отдела сквозь адаптер, приём раздела и базу (spec 0100 §3, #1523): чужое письмо не
останавливает ящик, пачка ограничена размером, история ящика в раздел не идёт."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from hospitality.integrations.mailbox.imap_smtp import ImapSmtpMailboxAdapter, list_accounts
from hospitality.integrations.mailbox.imap_smtp import imap as imap_module
from hospitality.modules.sales.api import sync_mailboxes
from hospitality.modules.sales.mail_models import SalesMailboxState, SalesMessage
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.ports.mailbox import mailbox_or_none, set_mailbox
from hospitality.shared.tenancy import tenant_context
from tests.mail_server_sim import Box, MailServerSim, client_context
from tests.mailbox_harness import provision_mailbox, sim_username
from tests.test_mailbox_letters import TEXT, TRAPS, letter

MAILBOX = "sales@hotel.example"
WHEN = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

pytestmark = pytest.mark.usefixtures("canonical_database", "fake_file_storage")


@pytest.fixture
async def sim() -> AsyncIterator[MailServerSim]:
    server = await MailServerSim().start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def adapter() -> Iterator[ImapSmtpMailboxAdapter]:
    previous = mailbox_or_none()
    live = ImapSmtpMailboxAdapter(ssl_context=client_context(), timeout=5, batch_size=4)
    set_mailbox(live)
    try:
        yield live
    finally:
        if previous is not None:
            set_mailbox(previous)


async def _hotel(
    sim: MailServerSim, *, read_since: date | None = date(2026, 1, 1)
) -> tuple[uuid.UUID, Box]:
    tenant_id = uuid.uuid4()
    box = sim.add_box(sim_username(tenant_id, MAILBOX), "s3cret")
    await provision_mailbox(sim, tenant_id, MAILBOX, save_to_sent=False, read_since=read_since)
    return tenant_id, box


def _good(number: int, body: str = TEXT) -> bytes:
    return letter(body, "From: client@company.example", f"Message-ID: <good{number}@x>")


async def test_trap_letters_do_not_stop_the_mailbox(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    """За каждым письмом-ловушкой стоит обычное: все обычные в разделе за один проход."""
    tenant_id, box = await _hotel(sim)
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        sales_enabled=True,
        sales=SalesConfig.model_validate(
            {"mailboxes": [{"department": "rooms", "address": MAILBOX}]}
        ),
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)
    for number in range(5):  # целая пачка писем без отправителя — проход на ней не кончается
        box.inbox.add(letter(TEXT, f"Subject: {number}"), WHEN)
    for number, trap in enumerate(TRAPS.values()):
        box.inbox.add(trap, WHEN)
        box.inbox.add(_good(number), WHEN)

    await sync_mailboxes()

    with tenant_context(tenant_id):
        async with session_scope() as session:
            stored = set(await session.scalars(select(SalesMessage.external_id)))
            cursor = await session.scalar(select(SalesMailboxState.cursor))
    assert {f"<good{number}@x>" for number in range(len(TRAPS))} <= stored
    assert len(stored) == 2 * len(TRAPS)  # и сами ловушки пришли — по заголовкам
    assert cursor == f"7:{len(box.inbox.letters)}"


async def test_batch_is_cut_by_size_but_never_empty(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, box = await _hotel(sim)
    huge = _good(0, "\r\n" + "x" * 5000)
    small = [_good(number) for number in range(1, 4)]
    for raw in (huge, *small):
        box.inbox.add(raw, WHEN)
    monkeypatch.setattr(imap_module, "MAX_BATCH_BYTES", len(small[0]) + len(small[1]))

    cursor, batches = None, []
    for _ in range(3):
        batch = await adapter.fetch_messages(tenant_id, MAILBOX, cursor=cursor)
        batches.append([mail.message_id for mail in batch.messages])
        cursor = batch.cursor

    assert batches == [["<good0@x>"], ["<good1@x>", "<good2@x>"], ["<good3@x>"]]


async def test_letters_that_came_before_the_mailbox_was_set_up_are_not_read(
    sim: MailServerSim, adapter: ImapSmtpMailboxAdapter
) -> None:
    tenant_id, box = await _hotel(sim, read_since=None)
    today = utc_now()
    for number in range(6):
        box.inbox.add(_good(number), today - timedelta(days=2))
    box.inbox.add(_good(6), today - timedelta(days=1))  # сервер западнее UTC: у него ещё вчера
    box.inbox.add(_good(7), today)

    batch = await adapter.fetch_messages(tenant_id, MAILBOX, cursor=None)
    assert [mail.message_id for mail in batch.messages] == ["<good6@x>", "<good7@x>"]
    assert batch.cursor == "7:8"
    assert (await adapter.fetch_messages(tenant_id, MAILBOX, cursor="7:8")).messages == ()


async def test_new_password_keeps_the_day_the_mailbox_is_read_from(sim: MailServerSim) -> None:
    """Пароль сломался и заменён через неделю: письма этой недели всё ещё придут."""
    tenant_id, _ = await _hotel(sim, read_since=date(2026, 12, 1))
    await provision_mailbox(sim, tenant_id, MAILBOX, save_to_sent=False, read_since=None)
    (account,) = await list_accounts(tenant_id)
    assert account.read_since == date(2026, 12, 1)

    await provision_mailbox(
        sim, tenant_id, MAILBOX, save_to_sent=False, read_since=date(2026, 12, 10)
    )
    (account,) = await list_accounts(tenant_id)
    assert account.read_since == date(2026, 12, 10)
