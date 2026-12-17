"""Фикстуры тестов канала WhatsApp (spec 0102 §7).

Payload'ы — по примерам документации Meta (канал — не порт, Fake не нужен, FOUNDATION
§8). Номер гостя в тестах — из диапазона, которого нет в реальной нумерации РК
(+7 000…), и проверки «номер не попал» ищут именно его.

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная.
"""

# ruff: noqa: F811

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.ai.gateway.api import MockLlmProvider
from hospitality.app import create_app
from hospitality.channels.whatsapp.client import WhatsAppApiError
from hospitality.channels.whatsapp.router import (
    get_whatsapp_orchestrator_provider,
    get_whatsapp_sender,
)
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _frozen_ratelimit_clock,
    _isolated_event_subscribers,
    canonical_database,
    migrated_database_name,
    service_requests_enabled,
)

DEMO_TENANT_SLUG = "demo-hotel"
APP_SECRET = "test-app-secret"  # noqa: S105 — тестовое значение
VERIFY_TOKEN = "test-verify-token"  # noqa: S105 — тестовое значение
CHAT_KEY_SECRET = "test-chat-key"  # noqa: S105 — тестовое значение
PHONE_NUMBER_ID = "106540352242922"
GUEST_WA_ID = "70001234567"
BOT_REPLY = "Здравствуйте! Чем помочь?"

WHATSAPP_ENV = {
    "ENABLE_WHATSAPP": "true",
    "WHATSAPP_APP_SECRET": APP_SECRET,
    "WHATSAPP_VERIFY_TOKEN": VERIFY_TOKEN,
    "WHATSAPP_ACCESS_TOKEN": "test-access-token",
    "WHATSAPP_CHAT_KEY": CHAT_KEY_SECRET,
    "WHATSAPP_PHONE_NUMBER_ID": PHONE_NUMBER_ID,
    "WHATSAPP_TENANT_SLUG": DEMO_TENANT_SLUG,
}


def sent_wamid(number: int, to: str = GUEST_WA_ID) -> str:
    """wamid N-го отправленного: номер собеседника внутри, как у Meta (там — в base64).

    Проверки «номер не попал» ищут `GUEST_WA_ID` и потому ловят и сохранённый wamid.
    """
    return f"wamid.{to}.{number}"


class RecordingWhatsAppSender:
    """Фейк порта `WhatsAppSender`: копит отправленное; `fail_with` — ошибка следующих вызовов."""

    def __init__(self) -> None:
        self.texts: list[tuple[str, str]] = []
        self.buttons: list[tuple[str, str, list[tuple[str, str]]]] = []
        self.templates: list[tuple[str, str, str, list[str]]] = []
        self.fail_with: Exception | None = None
        self.fail_text_with: Exception | None = None

    def _wamid(self, to: str) -> str:
        return sent_wamid(len(self.texts) + len(self.buttons) + len(self.templates), to)

    async def send_text(self, to: str, text: str) -> str | None:
        if self.fail_with is not None:
            raise self.fail_with
        if self.fail_text_with is not None:
            raise self.fail_text_with
        self.texts.append((to, text))
        return self._wamid(to)

    async def send_buttons(
        self, to: str, text: str, buttons: Sequence[tuple[str, str]]
    ) -> str | None:
        if self.fail_with is not None:
            raise self.fail_with
        self.buttons.append((to, text, list(buttons)))
        return self._wamid(to)

    async def send_template(
        self, to: str, name: str, language: str, parameters: Sequence[str]
    ) -> str | None:
        if self.fail_with is not None:
            raise self.fail_with
        self.templates.append((to, name, language, list(parameters)))
        return self._wamid(to)


def window_closed_error() -> WhatsAppApiError:
    return WhatsAppApiError(status_code=400, meta_code=131047, title="Re-engagement message")


def enable_whatsapp(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    for name, value in {**WHATSAPP_ENV, **overrides}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def text_message(wamid: str, text: str, *, wa_id: str = GUEST_WA_ID, ts: int = 0) -> dict[str, Any]:
    return {
        "from": wa_id,
        "id": wamid,
        "timestamp": str(ts or 1_765_000_000),
        "type": "text",
        "text": {"body": text},
    }


def button_message(wamid: str, button_id: str, *, wa_id: str = GUEST_WA_ID) -> dict[str, Any]:
    return {
        "from": wa_id,
        "id": wamid,
        "timestamp": "1765000000",
        "type": "interactive",
        "context": {"from": PHONE_NUMBER_ID, "id": "wamid.screen"},
        "interactive": {"type": "button_reply", "button_reply": {"id": button_id, "title": "x"}},
    }


def webhook_payload(
    *,
    messages: list[dict[str, Any]] | None = None,
    statuses: list[dict[str, Any]] | None = None,
    phone_number_id: str = PHONE_NUMBER_ID,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "70000000000", "phone_number_id": phone_number_id},
    }
    if messages is not None:
        value["contacts"] = [{"profile": {"name": "Guest"}, "wa_id": GUEST_WA_ID}]
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": value}]}],
    }


async def post_webhook(
    client: AsyncClient, payload: dict[str, Any], *, signature: str | None = None
) -> Any:
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    headers["X-Hub-Signature-256"] = signature if signature is not None else sign(body)
    return await client.post("/channels/whatsapp/webhook", content=body, headers=headers)


@pytest.fixture
async def demo_tenant(canonical_database: None) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=DEMO_TENANT_SLUG, name="Demo Hotel")
        session.add(tenant)
        await session.flush()
        return tenant.id


@pytest.fixture
async def whatsapp(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncClient, RecordingWhatsAppSender, uuid.UUID]]:
    """Клиент вебхука с включённым каналом, фейк-отправителем и фейк-моделью."""
    enable_whatsapp(monkeypatch)
    app = create_app()
    sender = RecordingWhatsAppSender()
    app.dependency_overrides[get_whatsapp_sender] = lambda: sender
    app.dependency_overrides[get_whatsapp_orchestrator_provider] = lambda: MockLlmProvider(
        text=BOT_REPLY
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, sender, demo_tenant
    get_settings.cache_clear()
