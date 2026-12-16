"""Гость в WhatsApp: согласие, привязка кодом, ход, номер вне журнала (spec 0102 §3.3–3.7)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import select, text

from hospitality.ai import urgency
from hospitality.channels.common.consent import CONSENT_VERSION, consent_text
from hospitality.channels.common.models import Conversation, Message, MessageDirection
from hospitality.channels.whatsapp.consent import consent_button_id, consent_buttons
from hospitality.channels.whatsapp.models import WhatsAppContact
from hospitality.channels.whatsapp.normalize import chat_key
from hospitality.channels.whatsapp.tests.conftest import (
    BOT_REPLY,
    CHAT_KEY_SECRET,
    DEMO_TENANT_SLUG,
    GUEST_WA_ID,
    RecordingWhatsAppSender,
    button_message,
    post_webhook,
    text_message,
    webhook_payload,
)
from hospitality.modules.guests import api as guests_api
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import deliver_pending_events
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

Client = tuple[AsyncClient, RecordingWhatsAppSender, uuid.UUID]
CHAT = chat_key(GUEST_WA_ID, CHAT_KEY_SECRET)


@pytest.fixture
async def stand(whatsapp: Client, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Client]:
    fake_redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    yield whatsapp


async def _send(client: AsyncClient, *messages: dict[str, object]) -> None:
    response = await post_webhook(client, webhook_payload(messages=list(messages)))
    assert response.status_code == 200


async def _messages(tenant_id: uuid.UUID) -> list[Message]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(Message).order_by(Message.created_at)))


async def _contact(tenant_id: uuid.UUID) -> WhatsAppContact | None:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return await session.scalar(select(WhatsAppContact))


async def _consent(client: AsyncClient, language: str = "ru") -> None:
    await _send(client, text_message("w-hi", "Здравствуйте"))
    await _send(client, button_message("w-ok", consent_button_id(language)))


async def test_first_message_gets_consent_screen_and_nothing_is_stored(stand: Client) -> None:
    client, sender, tenant_id = stand
    await _send(client, text_message("w1", "Здравствуйте, нужен утюг"))
    (screen,) = sender.buttons
    to, text, buttons = screen
    assert to == GUEST_WA_ID
    assert text == consent_text(None, tenant_slug=DEMO_TENANT_SLUG)
    assert buttons == consent_buttons()
    assert [title for _, title in buttons] == ["Жалғастыру", "Продолжить", "Continue"]
    assert all(len(title) <= 20 for _, title in buttons)
    # Ни текста гостя, ни его номера: только наш экран исходящим.
    stored = await _messages(tenant_id)
    assert [m.direction for m in stored] == [MessageDirection.OUTBOUND]
    assert await _contact(tenant_id) is None

    # Повтор того же вебхука второго экрана не шлёт; новое сообщение — шлёт.
    await _send(client, text_message("w1", "Здравствуйте, нужен утюг"))
    assert len(sender.buttons) == 1
    await _send(client, text_message("w2", "алло"))
    assert len(sender.buttons) == 2


async def test_consent_button_records_consent_number_and_language(stand: Client) -> None:
    client, sender, tenant_id = stand
    await _consent(client, "kk")
    contact = await _contact(tenant_id)
    assert contact is not None
    assert contact.wa_id == GUEST_WA_ID
    assert contact.language == "kk"
    with tenant_context(tenant_id):
        async with session_scope() as session:
            conversation = await session.scalar(select(Conversation))
    assert conversation is not None and conversation.consent_version == CONSENT_VERSION
    (greeting,) = sender.texts
    assert greeting[0] == GUEST_WA_ID
    # Непривязанному сразу говорят, с чего начать — на выбранном языке (kk).
    assert "бөлме" in greeting[1].lower()

    # Повтор нажатия второй раз не здоровается.
    await _send(client, button_message("w-ok", consent_button_id("kk")))
    assert len(sender.texts) == 1


async def test_stale_consent_button_shows_screen_again(stand: Client) -> None:
    client, sender, tenant_id = stand
    await _send(client, button_message("w1", consent_button_id("ru", version="2020-01-01-v1")))
    assert len(sender.buttons) == 1
    assert await _contact(tenant_id) is None


async def test_emergency_before_consent_gets_emergency_text_without_storing(
    stand: Client,
) -> None:
    client, sender, tenant_id = stand
    await _send(client, text_message("w1", "пожар в коридоре!"))
    assert [text for _, text in sender.texts] == [urgency.emergency_reply("ru", None)]
    assert sender.buttons == []
    assert all(m.direction is MessageDirection.OUTBOUND for m in await _messages(tenant_id))
    assert await deliver_pending_events() == 0


async def test_code_binds_and_bound_guest_gets_model_turn(stand: Client) -> None:
    client, sender, tenant_id = stand
    with tenant_context(tenant_id):
        stay = await guests_api.check_in(
            guests_api.StayCheckIn(room_number="305", check_out_at=utc_now() + timedelta(days=1))
        )
    await deliver_pending_events()
    await _consent(client)
    code = guests_api.format_access_code(stay.access_code)

    await _send(client, text_message("w3", f"305 {code}"))
    await _send(client, text_message("w4", "Где завтрак?"))

    replies = [text for _, text in sender.texts]
    assert replies[-2] == "Готово, номер 305 подключён. Напишите, чем помочь."
    assert replies[-1] == BOT_REPLY
    with tenant_context(tenant_id):
        async with session_scope() as session:
            identities = (
                await session.execute(text("SELECT kind, external_id FROM guest_identities"))
            ).all()
    assert [tuple(row) for row in identities] == [
        (guests_api.GuestIdentityKind.WHATSAPP.value, CHAT)
    ]
    stored = [m.text or "" for m in await _messages(tenant_id)]
    assert "305 [код заселения]" in stored
    assert not any(stay.access_code in text for text in stored)


async def test_phone_number_never_reaches_conversations_identities_or_logs(
    stand: Client,
) -> None:
    client, _, tenant_id = stand
    with structlog.testing.capture_logs() as logs:
        await _consent(client)
        await _send(client, text_message("w3", "Где завтрак?"))
    assert GUEST_WA_ID not in repr(logs)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            external_ids = list(await session.scalars(select(Conversation.external_id)))
    assert external_ids == [CHAT]
    assert CHAT.startswith("wa-") and GUEST_WA_ID not in CHAT


async def test_window_moves_forward_only(stand: Client) -> None:
    client, _, tenant_id = stand
    await _consent(client)
    late = int(datetime(2026, 12, 16, 12, tzinfo=UTC).timestamp())
    early = late - 3600
    await _send(client, text_message("w5", "раз", ts=late))
    await _send(client, text_message("w6", "два", ts=early))  # опоздавший вебхук
    contact = await _contact(tenant_id)
    assert contact is not None
    assert contact.last_inbound_at == datetime.fromtimestamp(late, tz=UTC)


async def test_unsupported_message_after_consent_gets_fixed_reply(stand: Client) -> None:
    client, sender, _ = stand
    await _consent(client)
    image = {**text_message("w7", ""), "type": "image", "image": {"id": "media"}}
    image.pop("text")
    await _send(client, image)
    assert "текст" in sender.texts[-1][1].lower() or "text" in sender.texts[-1][1].lower()
