"""Исходящие WhatsApp: wamid только хэшем, потолки отеля и ответа ЧП (spec 0102 §3.4, §4.6)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import select

from hospitality.ai import urgency
from hospitality.channels.common.chat_limits import RATE_LIMITED_REPLY
from hospitality.channels.common.guest_turn import UNSUPPORTED_REPLY
from hospitality.channels.common.models import Message
from hospitality.channels.whatsapp.ceiling import (
    ERR_WHATSAPP_OUTBOUND_CEILING,
    WhatsAppOutboundCeilingReached,
    build_ceiling_alert_handler,
)
from hospitality.channels.whatsapp.consent import consent_button_id
from hospitality.channels.whatsapp.models import WhatsAppSentMessage
from hospitality.channels.whatsapp.normalize import message_ref
from hospitality.channels.whatsapp.tests.conftest import (
    GUEST_WA_ID,
    RecordingWhatsAppSender,
    button_message,
    enable_whatsapp,
    post_webhook,
    sent_wamid,
    text_message,
    webhook_payload,
)
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

Client = tuple[AsyncClient, RecordingWhatsAppSender, uuid.UUID]
FIRE = "пожар в коридоре!"
# Входящий wamid, как у Meta, несёт номер собеседника.
INBOUND = f"wamid.{GUEST_WA_ID}.in"


@pytest.fixture
async def stand(whatsapp: Client, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Client]:
    fake_redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    yield whatsapp


async def _send(client: AsyncClient, *messages: dict[str, object]) -> None:
    response = await post_webhook(client, webhook_payload(messages=list(messages)))
    assert response.status_code == 200


async def _consent(client: AsyncClient) -> None:
    await _send(client, text_message(f"{INBOUND}.hi", "Здравствуйте"))
    await _send(client, button_message(f"{INBOUND}.ok", consent_button_id("ru")))


async def _ceiling_events(tenant_id: uuid.UUID) -> int:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent.id).where(
                OutboxEvent.tenant_id == tenant_id,
                OutboxEvent.event_name == WhatsAppOutboundCeilingReached.event_name,
            )
        )
        return len(list(rows))


async def test_wamid_is_stored_only_as_hash_and_statuses_still_match(stand: Client) -> None:
    client, sender, tenant_id = stand
    await _send(client, text_message(f"{INBOUND}.0", FIRE))  # ЧП до согласия — исходящее
    await _consent(client)
    await _send(client, text_message(f"{INBOUND}.1", "Где завтрак?"))
    status = {"id": sent_wamid(1), "status": "sent", "pricing": {"billable": True}}
    assert (await post_webhook(client, webhook_payload(statuses=[status]))).status_code == 200

    with tenant_context(tenant_id):
        async with session_scope() as session:
            messages = list(await session.scalars(select(Message)))
            sent = list(await session.scalars(select(WhatsAppSentMessage)))
    stored = [m.external_message_id or "" for m in messages]
    stored += [m.idempotency_key or "" for m in messages]
    stored += [row.wamid for row in sent]
    assert len(sent) == len(sender.texts) + len(sender.buttons) >= 3
    assert not any(GUEST_WA_ID in value for value in stored)
    assert message_ref(f"{INBOUND}.1") in stored
    billed = [row for row in sent if row.billable]
    assert [row.wamid for row in billed] == [message_ref(sent_wamid(1))]


async def test_emergency_before_consent_is_answered_once_per_window(stand: Client) -> None:
    client, sender, _ = stand
    for number in range(3):
        await _send(client, text_message(f"w{number}", FIRE))
    assert [text for _, text in sender.texts] == [urgency.emergency_reply("ru", None)]
    assert sender.buttons == []


async def test_unbound_emergency_is_answered_once_per_window(stand: Client) -> None:
    client, sender, _ = stand
    await _consent(client)
    greeted = len(sender.texts)
    for number in range(3):
        await _send(client, text_message(f"w{number}", FIRE))
    assert [text for _, text in sender.texts[greeted:]] == [urgency.emergency_reply("ru", None)]


async def test_unsupported_messages_count_against_the_chat_limit(
    stand: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sender, _ = stand
    enable_whatsapp(monkeypatch, GUEST_CHAT_RATE_LIMIT_MESSAGES="3")
    await _consent(client)  # экран согласия — первое сообщение в окне лимита
    greeted = len(sender.texts)
    for number in range(4):
        image = {**text_message(f"w{number}", ""), "type": "image", "image": {"id": "media"}}
        image.pop("text")
        await _send(client, image)
    replies = [text for _, text in sender.texts[greeted:]]
    assert replies == [UNSUPPORTED_REPLY, UNSUPPORTED_REPLY, RATE_LIMITED_REPLY]


async def test_daily_ceiling_stops_outbound_and_queues_one_alert(
    stand: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sender, tenant_id = stand
    enable_whatsapp(monkeypatch, WHATSAPP_DAILY_OUTBOUND_LIMIT="2")
    with structlog.testing.capture_logs() as logs:
        for number in range(4):
            await _send(client, text_message(f"w{number}", f"алло {number}"))
    assert len(sender.buttons) == 2
    refusals = [e for e in logs if e.get("error_code") == ERR_WHATSAPP_OUTBOUND_CEILING]
    assert [e["count"] for e in refusals] == [3, 4]
    assert await _ceiling_events(tenant_id) == 1
    with tenant_context(tenant_id):
        async with session_scope() as session:
            assert len(list(await session.scalars(select(WhatsAppSentMessage)))) == 2


async def test_emergency_text_goes_out_over_the_ceiling(
    stand: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sender, _ = stand
    enable_whatsapp(monkeypatch, WHATSAPP_DAILY_OUTBOUND_LIMIT="1")
    await _send(client, text_message("w0", "алло"))
    await _send(client, text_message("w1", "алло ещё"))  # сверх потолка — без экрана
    await _send(client, text_message("w2", FIRE))
    assert len(sender.buttons) == 1
    assert [text for _, text in sender.texts] == [urgency.emergency_reply("ru", None)]


async def test_zero_ceiling_is_off(stand: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    client, sender, tenant_id = stand
    enable_whatsapp(monkeypatch, WHATSAPP_DAILY_OUTBOUND_LIMIT="0")
    for number in range(3):
        await _send(client, text_message(f"w{number}", f"алло {number}"))
    assert len(sender.buttons) == 3
    assert await _ceiling_events(tenant_id) == 0


async def test_ceiling_alert_goes_to_the_team_channel(demo_tenant: uuid.UUID) -> None:
    sent: list[str] = []

    async def alert(text: str) -> None:
        sent.append(text)

    with tenant_context(demo_tenant):
        await build_ceiling_alert_handler(alert)(WhatsAppOutboundCeilingReached(limit=500))
        with structlog.testing.capture_logs() as logs:
            await build_ceiling_alert_handler(None)(WhatsAppOutboundCeilingReached(limit=500))
    (text,) = sent
    assert f"{ERR_WHATSAPP_OUTBOUND_CEILING}: WhatsApp: дневной потолок исходящих выбран" in text
    assert "ушло 500 сообщений" in text and str(demo_tenant) in text
    assert text.endswith("/docs/runbooks/errors.md#err-whatsapp-007")
    assert [e["event"] for e in logs] == ["whatsapp_ceiling_alert_skipped"]
