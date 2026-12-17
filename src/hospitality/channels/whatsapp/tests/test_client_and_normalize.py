"""Форма запроса к Cloud API и нормализация входящих (spec 0102 §2, §3.3–3.4). Без БД и сети."""

from __future__ import annotations

import json

import httpx
import pytest

from hospitality.channels.base import MessageKind
from hospitality.channels.whatsapp.client import HttpxWhatsAppSender, WhatsAppApiError
from hospitality.channels.whatsapp.normalize import (
    bounded_key,
    chat_key,
    message_ref,
    normalize_message,
)
from hospitality.channels.whatsapp.schemas import WhatsAppInboundMessage
from hospitality.channels.whatsapp.tests.conftest import GUEST_WA_ID, button_message, text_message

TOKEN = "secret-token"  # noqa: S105 — тестовое значение


def _sender(handler: httpx.MockTransport) -> HttpxWhatsAppSender:
    return HttpxWhatsAppSender(
        access_token=TOKEN,
        phone_number_id="123",
        api_base_url="https://graph.example",
        api_version="v26.0",
        transport=handler,
    )


async def test_text_request_shape_and_wamid() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.ABC"}]})

    wamid = await _sender(httpx.MockTransport(handle)).send_text(GUEST_WA_ID, "привет")
    assert wamid == "wamid.ABC"
    (request,) = seen
    assert str(request.url) == "https://graph.example/v26.0/123/messages"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": GUEST_WA_ID,
        "type": "text",
        "text": {"body": "привет", "preview_url": False},
    }


async def test_buttons_and_template_bodies() -> None:
    bodies: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": "w"}]})

    sender = _sender(httpx.MockTransport(handle))
    await sender.send_buttons(GUEST_WA_ID, "текст", [("a", "A"), ("b", "B")])
    await sender.send_template(GUEST_WA_ID, "request_done", "ru", ["суть"])
    buttons, template = bodies
    assert buttons["interactive"] == {
        "type": "button",
        "body": {"text": "текст"},
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": "a", "title": "A"}},
                {"type": "reply", "reply": {"id": "b", "title": "B"}},
            ]
        },
    }
    assert template["template"] == {
        "name": "request_done",
        "language": {"code": "ru"},
        "components": [{"type": "body", "parameters": [{"type": "text", "text": "суть"}]}],
    }


async def test_error_carries_meta_code_without_token() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"code": 131047, "message": "Re-engagement message"}}
        )

    with pytest.raises(WhatsAppApiError) as raised:
        await _sender(httpx.MockTransport(handle)).send_text(GUEST_WA_ID, "x")
    assert raised.value.window_closed
    assert raised.value.meta_code == 131047
    assert TOKEN not in str(raised.value)


def test_chat_key_is_stable_pseudonym() -> None:
    key = chat_key(GUEST_WA_ID, "k1")
    assert key == chat_key("+" + GUEST_WA_ID, "k1")
    assert key != chat_key(GUEST_WA_ID, "k2")
    assert key.startswith("wa-") and len(key) == 35
    assert GUEST_WA_ID not in key


def test_bounded_key_fits_the_column() -> None:
    assert bounded_key("p:", "short") == "p:short"
    long_key = bounded_key("whatsapp:message:", "w" * 300)
    assert len(long_key) <= 128 and long_key.startswith("whatsapp:message:sha256:")


def test_normalization_kinds() -> None:
    text = normalize_message(WhatsAppInboundMessage.model_validate(text_message("w1", "hi")), "c")
    assert text is not None and text.kind is MessageKind.TEXT and text.text == "hi"
    assert text.external_message_id == message_ref("w1")
    assert text.idempotency_key == "whatsapp:message:" + message_ref("w1")
    assert text.actor_external_id == "c"  # псевдоним, не номер

    button = normalize_message(
        WhatsAppInboundMessage.model_validate(button_message("w2", "consent:v:ru")), "c"
    )
    assert button is not None and button.kind is MessageKind.CALLBACK
    assert button.text == "consent:v:ru"
    assert button.reply_to is not None

    voice = {**text_message("w3", ""), "type": "audio", "audio": {"id": "m"}}
    voice.pop("text")
    unsupported = normalize_message(WhatsAppInboundMessage.model_validate(voice), "c")
    assert unsupported is not None and unsupported.kind is MessageKind.UNSUPPORTED

    for ignored_type in ("reaction", "system", "request_welcome"):
        ignored = {**text_message("w4", ""), "type": ignored_type}
        assert normalize_message(WhatsAppInboundMessage.model_validate(ignored), "c") is None
