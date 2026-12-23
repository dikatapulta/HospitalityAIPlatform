"""Дожим ответа в WhatsApp (spec 0102 §4.1): канон `telegram/redelivery.py`, адрес — из контакта."""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
import structlog
from sqlalchemy import select

from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.common.models import Message
from hospitality.channels.common.store import ensure_conversation, record_consent
from hospitality.channels.whatsapp import redelivery
from hospitality.channels.whatsapp.normalize import CHANNEL, chat_key
from hospitality.channels.whatsapp.outbound import ReplyDelivery, send_reply
from hospitality.channels.whatsapp.redelivery import (
    ERR_WHATSAPP_REPLY_LOST,
    WhatsAppReplyUndelivered,
    redeliver_reply,
)
from hospitality.channels.whatsapp.store import remember_contact
from hospitality.channels.whatsapp.tests.conftest import (
    CHAT_KEY_SECRET,
    GUEST_WA_ID,
    RecordingWhatsAppSender,
    enable_whatsapp,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import deliver_pending_events
from hospitality.shared.tenancy import tenant_context

CHAT = chat_key(GUEST_WA_ID, CHAT_KEY_SECRET)


@pytest.fixture(autouse=True)
def _whatsapp_enabled(demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """Дожим шлёт только при включённом канале — после базы, как `stand` в test_push."""
    enable_whatsapp(monkeypatch)


async def _conversation(tenant_id: uuid.UUID, *, with_contact: bool = True) -> uuid.UUID:
    with tenant_context(tenant_id):
        conversation_id = await ensure_conversation(CHANNEL, CHAT)
        await record_consent(conversation_id, CONSENT_VERSION)
        if with_contact:
            await remember_contact(conversation_id, GUEST_WA_ID, utc_now(), language="ru")
    return conversation_id


async def _texts(tenant_id: uuid.UUID) -> list[str]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return [text or "" for text in await session.scalars(select(Message.text))]


async def test_failed_reply_is_queued_and_redelivered_once(demo_tenant: uuid.UUID) -> None:
    conversation_id = await _conversation(demo_tenant)
    sender = RecordingWhatsAppSender()
    sender.fail_with = httpx.ConnectError("down")
    with tenant_context(demo_tenant):
        outcome = await send_reply(
            conversation_id, GUEST_WA_ID, CHAT, "Принял", sender=sender, correlation_id="c"
        )
    assert outcome.delivery is ReplyDelivery.QUEUED
    assert await _texts(demo_tenant) == []

    sender.fail_with = None
    redelivery.register(sender=sender)
    assert await deliver_pending_events() == 1
    assert sender.texts == [(GUEST_WA_ID, "Принял")]
    assert await _texts(demo_tenant) == ["Принял"]


async def test_reply_queued_before_switch_off_is_not_sent(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Выключатель сняли, токен остался в .env: дожим ответ не шлёт, как и итог (#1689)."""
    conversation_id = await _conversation(demo_tenant)
    sender = RecordingWhatsAppSender()
    enable_whatsapp(monkeypatch, ENABLE_WHATSAPP="false")
    event = WhatsAppReplyUndelivered(
        conversation_id=conversation_id,
        chat_id=CHAT,
        text="Принял",
        idempotency_key="whatsapp:reply:off",
        queued_at=utc_now(),
    )
    with tenant_context(demo_tenant), structlog.testing.capture_logs() as logs:
        await redeliver_reply(event, sender=sender)
    assert sender.texts == []
    (lost,) = [entry for entry in logs if entry["event"] == "whatsapp_reply_lost"]
    assert (lost["error_code"], lost["reason"]) == (ERR_WHATSAPP_REPLY_LOST, "disabled")


async def test_stale_reply_is_lost_loudly(demo_tenant: uuid.UUID) -> None:
    conversation_id = await _conversation(demo_tenant)
    sender = RecordingWhatsAppSender()
    event = WhatsAppReplyUndelivered(
        conversation_id=conversation_id,
        chat_id=CHAT,
        text="поздно",
        idempotency_key="whatsapp:reply:x",
        queued_at=utc_now() - timedelta(minutes=11),
    )
    with tenant_context(demo_tenant), structlog.testing.capture_logs() as logs:
        await redeliver_reply(event, sender=sender)
    assert sender.texts == []
    assert any(
        log.get("error_code") == ERR_WHATSAPP_REPLY_LOST and log.get("reason") == "too_stale"
        for log in logs
    )


@pytest.mark.parametrize("buttons", [None, [("consent:v:ru", "Продолжить")]])
async def test_reply_before_consent_is_not_queued(
    demo_tenant: uuid.UUID, buttons: list[tuple[str, str]] | None
) -> None:
    """До согласия номера нет — дожимать некуда: ERROR `no_contact`, очередь пуста."""
    conversation_id = await _conversation(demo_tenant, with_contact=False)
    sender = RecordingWhatsAppSender()
    sender.fail_with = httpx.ConnectError("down")
    with tenant_context(demo_tenant), structlog.testing.capture_logs() as logs:
        outcome = await send_reply(
            conversation_id,
            GUEST_WA_ID,
            CHAT,
            "экран",
            sender=sender,
            correlation_id="c",
            buttons=buttons,
        )
    assert outcome.delivery is ReplyDelivery.LOST
    assert any(log.get("reason") == "no_contact" for log in logs)
    assert GUEST_WA_ID not in repr(logs)
    assert await deliver_pending_events() == 0
