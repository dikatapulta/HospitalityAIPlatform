"""Команда суперадмина `mailbox_account` (#1523): завести, проверить, показать, убрать ящик."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest

from hospitality.integrations.mailbox.imap_smtp import MailboxAccountSettings, load_account
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.tools import mailbox_account
from hospitality.tools.mailbox_account import (
    MailboxAccountError,
    check_account,
    drop_account,
    main,
    set_account,
    settings_from,
    show_accounts,
)
from tests.mail_server_sim import HOST, MailServerSim, client_context

SLUG = "mail-hotel"
MAILBOX = "sales@hotel.example"
PASSWORD = "app-password-1"

pytestmark = pytest.mark.usefixtures("canonical_database", "fake_file_storage")


@pytest.fixture
async def sim() -> AsyncIterator[MailServerSim]:
    server = await MailServerSim().start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
async def tenant_id() -> uuid.UUID:
    tenant = Tenant(id=uuid.uuid4(), slug=SLUG, name="Hotel")
    async with platform_session_scope() as session:
        session.add(tenant)
    return tenant.id


def _args(sim: MailServerSim, *extra: str) -> list[str]:
    return [
        "set",
        SLUG,
        MAILBOX,
        "--imap-host",
        HOST,
        "--imap-port",
        str(sim.imap_port),
        "--smtp-host",
        HOST,
        "--smtp-port",
        str(sim.smtp_port),
        "--username",
        "sales-login",
        *extra,
    ]


def _settings(sim: MailServerSim, *extra: str) -> MailboxAccountSettings:
    parsed = mailbox_account._build_parser().parse_args(_args(sim, *extra))
    return settings_from(parsed)


async def test_set_check_list_remove(sim: MailServerSim, tenant_id: uuid.UUID) -> None:
    box = sim.add_box("sales-login", PASSWORD)
    now = datetime.now(UTC)
    box.inbox.add(b"From: a@b.example\r\n\r\nold\r\n", now - timedelta(days=2))
    box.inbox.add(b"From: a@b.example\r\n\r\nhi\r\n", now)

    lines = await set_account(SLUG, _settings(sim, "--no-save-to-sent"), PASSWORD)
    assert lines[0] == f"Ящик {MAILBOX} заведён."
    eve = f"{utc_now() - timedelta(days=1):%d.%m.%Y}"
    assert lines[1] == f"В раздел идут письма, пришедшие с {eve}."
    assert "нет в TenantConfig.sales.mailboxes и prearrival.mailbox" in lines[2]

    healthy, report = await check_account(SLUG, MAILBOX, context=client_context())
    assert healthy is True
    assert report == [
        f"IMAP: да, во «Входящих» писем: 2, из них в раздел пойдут (пришли с {eve}): 1.",
        "«Отправленные»: Sent.",
        "SMTP: да, вход прошёл; письмо не отправлялось.",
    ]
    assert box.received == []  # проба письма не шлёт

    (row,) = await show_accounts(SLUG)
    assert "логин sales-login" in row and "копия в «Отправленные» — нет" in row
    assert row.endswith(f"письма с {eve}")
    assert PASSWORD not in row
    assert await drop_account(SLUG, MAILBOX) == [f"Ящик {MAILBOX} убран."]
    assert await load_account(tenant_id, MAILBOX) is None


async def test_check_names_the_reason_without_the_password(
    sim: MailServerSim, tenant_id: uuid.UUID
) -> None:
    sim.add_box("sales-login", "another-password")
    await set_account(SLUG, _settings(sim), PASSWORD)

    healthy, report = await check_account(SLUG, MAILBOX, context=client_context())

    assert healthy is False
    assert report[0] == "IMAP: нет — логин или пароль не подошли."
    assert report[-1] == "SMTP: нет — логин или пароль не подошли."
    assert all(PASSWORD not in line for line in report)


async def test_untrusted_certificate_and_missing_mailbox(
    sim: MailServerSim, tenant_id: uuid.UUID
) -> None:
    sim.add_box("sales-login", PASSWORD)
    await set_account(SLUG, _settings(sim), PASSWORD)

    healthy, report = await check_account(SLUG, MAILBOX)
    assert healthy is False and report[0].startswith("IMAP: нет — TLS не сложился")
    assert await check_account(SLUG, "other@hotel.example") == (
        False,
        ["IMAP: нет — ящик не заведён — сначала set."],
    )
    with pytest.raises(MailboxAccountError, match="не найден"):
        await show_accounts("no-such-hotel")


def test_since_sets_the_first_day(sim: MailServerSim) -> None:
    assert _settings(sim).read_since is None
    assert _settings(sim, "--since", "2026-12-01").read_since == date(2026, 12, 1)


def test_default_ports_follow_the_tls_kind(sim: MailServerSim) -> None:
    parsed = mailbox_account._build_parser().parse_args(
        ["set", SLUG, MAILBOX, "--imap-host", "imap.example", "--smtp-host", "smtp.example"]
        + ["--username", "u", "--imap-security", "starttls", "--smtp-security", "starttls"]
    )
    settings = settings_from(parsed)
    assert (settings.imap.port, settings.smtp.port) == (143, 587)


def test_main_refuses_mismatched_passwords_and_bad_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sim: MailServerSim
) -> None:
    prompts = iter(["first-password", "second-password"])
    monkeypatch.setattr(
        "hospitality.tools.mailbox_account.getpass.getpass", lambda _prompt: next(prompts)
    )
    assert main(_args(sim)) == 1
    assert "не совпали" in capsys.readouterr().err

    bad = _args(sim)
    bad[bad.index("--imap-host") + 1] = "imap host"
    assert main(bad) == 1
    assert "Параметры ящика не годятся" in capsys.readouterr().err
