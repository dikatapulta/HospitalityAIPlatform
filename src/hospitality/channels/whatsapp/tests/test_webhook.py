"""Вебхук WhatsApp: выключатель, подпись, подтверждение адреса, чужой номер (spec 0102 §3.1–3.2)."""

from __future__ import annotations

import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from hospitality.app import create_app
from hospitality.channels.common.models import Conversation
from hospitality.channels.whatsapp.router import ERR_WHATSAPP_BAD_SIGNATURE
from hospitality.channels.whatsapp.tests.conftest import (
    VERIFY_TOKEN,
    RecordingWhatsAppSender,
    enable_whatsapp,
    post_webhook,
    sign,
    text_message,
    webhook_payload,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context

Client = tuple[AsyncClient, RecordingWhatsAppSender, uuid.UUID]


async def _conversations(tenant_id: uuid.UUID) -> int:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return int(await session.scalar(select(func.count()).select_from(Conversation)) or 0)


async def test_disabled_channel_answers_404_before_any_check(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_whatsapp(monkeypatch, ENABLE_WHATSAPP="false")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        verify = await client.get(
            "/channels/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": VERIFY_TOKEN,
                "hub.challenge": "1",
            },
        )
        posted = await post_webhook(client, webhook_payload(messages=[text_message("w1", "hi")]))
    get_settings.cache_clear()
    assert verify.status_code == 404
    assert posted.status_code == 404
    assert await _conversations(demo_tenant) == 0


async def test_verification_echoes_challenge_for_matching_token(whatsapp: Client) -> None:
    client, _, _ = whatsapp
    response = await client.get(
        "/channels/whatsapp/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "42"},
    )
    assert response.status_code == 200
    assert response.text == "42"


@pytest.mark.parametrize(
    "params",
    [
        {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "42"},
        {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "42"},
        {"hub.mode": "subscribe", "hub.challenge": "42"},
    ],
)
async def test_verification_rejects_wrong_token_or_mode(
    whatsapp: Client, params: dict[str, str]
) -> None:
    client, _, _ = whatsapp
    response = await client.get("/channels/whatsapp/webhook", params=params)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == ERR_WHATSAPP_BAD_SIGNATURE


async def test_empty_verify_token_rejects_everything(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_whatsapp(monkeypatch, WHATSAPP_VERIFY_TOKEN="")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/channels/whatsapp/webhook",
            params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "42"},
        )
    get_settings.cache_clear()
    assert response.status_code == 403


@pytest.mark.parametrize("signature", ["", "sha256=deadbeef", sign(b"other body"), "md5=abc"])
async def test_bad_signature_is_403_and_stores_nothing(whatsapp: Client, signature: str) -> None:
    client, sender, tenant_id = whatsapp
    response = await post_webhook(
        client, webhook_payload(messages=[text_message("w1", "hi")]), signature=signature
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == ERR_WHATSAPP_BAD_SIGNATURE
    assert await _conversations(tenant_id) == 0
    assert sender.buttons == []


async def test_empty_app_secret_closes_webhook(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_whatsapp(monkeypatch, WHATSAPP_APP_SECRET="")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Подпись пустым ключом — тоже не пропуск: без проверки пустого секрета HMAC
        # пустым ключом совпал бы.
        payload = webhook_payload(messages=[text_message("w1", "hi")])
        signature = sign(json.dumps(payload).encode(), secret="")
        response = await post_webhook(client, payload, signature=signature)
    get_settings.cache_clear()
    assert response.status_code == 403
    assert await _conversations(demo_tenant) == 0


async def test_foreign_phone_number_is_ignored(whatsapp: Client) -> None:
    client, sender, tenant_id = whatsapp
    payload = webhook_payload(messages=[text_message("w1", "hi")], phone_number_id="999")
    response = await post_webhook(client, payload)
    assert response.status_code == 200
    assert await _conversations(tenant_id) == 0
    assert sender.buttons == [] and sender.texts == []


async def test_not_configured_channel_answers_200_without_processing(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_whatsapp(monkeypatch, WHATSAPP_CHAT_KEY="")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await post_webhook(client, webhook_payload(messages=[text_message("w1", "hi")]))
    get_settings.cache_clear()
    assert response.status_code == 200
    assert await _conversations(demo_tenant) == 0


async def test_signed_but_malformed_body_is_acknowledged(whatsapp: Client) -> None:
    client, _, tenant_id = whatsapp
    body = b'{"entry": "not a list"}'
    response = await client.post(
        "/channels/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": sign(body), "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert await _conversations(tenant_id) == 0


async def test_reaction_and_system_messages_are_ignored(whatsapp: Client) -> None:
    client, sender, tenant_id = whatsapp
    reaction = {**text_message("w1", ""), "type": "reaction", "reaction": {"emoji": "👍"}}
    reaction.pop("text")
    response = await post_webhook(client, webhook_payload(messages=[reaction]))
    assert response.status_code == 200
    assert await _conversations(tenant_id) == 0
    assert sender.buttons == []
