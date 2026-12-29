"""Потолок хода (spec 0055) обрывает настоящий SDK, а не только заглушку (#557).

`test_deadline.py` держит потолок на `_HangingProvider`, но в бою обрыв идёт отменой
задачи внутри SDK (`anthropic`/`openai` → httpx → httpcore). Версия SDK, которая
перехватит отмену, молча вернула бы гостю ожидание до таймаута SDK — заглушка этого
не заметит. Здесь сеть настоящая: локальный сервер принимает запрос и молчит, а
следующий запрос того же клиента получает ответ — пул соединений после обрыва цел.

Молчит сервер по флагу теста, а не «на первый запрос»: первый вызов процесса SDK сотни
миллисекунд собирает свои типы, под нагрузкой CI потолок наступал до отправки, и
молчание доставалось второму вызову (#1770). Поэтому вызов до обрыва — прогрев.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from hospitality.ai.gateway.anthropic_provider import AnthropicProvider
from hospitality.ai.gateway.deadline import Deadline
from hospitality.ai.gateway.openai_provider import OpenAIProvider
from hospitality.ai.gateway.provider import LlmProviderTimeoutError
from hospitality.ai.gateway.schemas import LlmMessage, LlmRequest
from hospitality.ai.gateway.service import _call_provider

REQUEST = LlmRequest(
    messages=[LlmMessage(role="user", content="Уберите номер, пожалуйста")],
    system="Ты — консьерж отеля.",
    max_tokens=50,
)

# Таймаут SDK намного больше потолка: обрыв обязан прийти от потолка, а не от SDK.
_SDK_TIMEOUT_SECONDS = 30.0
_DEADLINE_SECONDS = 1.0

_ANTHROPIC_BODY: dict[str, Any] = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-5-5",
    "content": [{"type": "text", "text": "Готово."}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 10, "output_tokens": 2},
}

_OPENAI_BODY: dict[str, Any] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 1,
    "status": "completed",
    "model": "gpt-6-luna",
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Готово.", "annotations": []}],
        }
    ],
    "usage": {
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 2,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 12,
    },
    "error": None,
    "incomplete_details": None,
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
}


class _SilenceableServer:
    """HTTP-сервер: отвечает телом, а при `silent` держит запрос без ответа."""

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = json.dumps(body).encode()
        self.requests = 0
        self.silent = False

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in head.decode("latin-1").split("\r\n"):
                    name, _, value = line.partition(":")
                    if name.strip().lower() == "content-length":
                        length = int(value)
                await reader.readexactly(length)
                self.requests += 1
                if self.silent:
                    await asyncio.Event().wait()  # молчит, пока клиент не оборвёт
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                    + f"content-length: {len(self._body)}\r\n\r\n".encode()
                    + self._body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()


async def _serve(body: dict[str, Any]) -> AsyncIterator[tuple[str, _SilenceableServer]]:
    handler = _SilenceableServer(body)
    server = await asyncio.start_server(handler.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", handler
    finally:
        server.close()


@pytest.fixture
async def anthropic_server() -> AsyncIterator[tuple[str, _SilenceableServer]]:
    async for served in _serve(_ANTHROPIC_BODY):
        yield served


@pytest.fixture
async def openai_server() -> AsyncIterator[tuple[str, _SilenceableServer]]:
    async for served in _serve(_OPENAI_BODY):
        yield served


async def _assert_cut_at_deadline_then_served(
    provider: AnthropicProvider | OpenAIProvider, server: _SilenceableServer
) -> None:
    assert (await _call_provider(provider, REQUEST, None)).text == "Готово."  # прогрев

    server.silent = True
    started = time.monotonic()
    with pytest.raises(LlmProviderTimeoutError):
        await _call_provider(provider, REQUEST, Deadline.after(_DEADLINE_SECONDS))
    elapsed = time.monotonic() - started

    assert _DEADLINE_SECONDS * 0.9 <= elapsed < _DEADLINE_SECONDS + 4.0
    assert server.requests == 2  # потолок оборвал ожидание ответа, а не подготовку запроса

    server.silent = False
    result = await _call_provider(provider, REQUEST, Deadline.after(10.0))
    assert result.text == "Готово."
    assert server.requests == 3


async def test_anthropic_sdk_call_is_cut_at_the_deadline(
    anthropic_server: tuple[str, _SilenceableServer],
) -> None:
    url, server = anthropic_server
    provider = AnthropicProvider(
        api_key="test-key", model="claude-haiku-5-5", timeout_seconds=_SDK_TIMEOUT_SECONDS
    )
    provider._client = provider._client.with_options(base_url=url)

    await _assert_cut_at_deadline_then_served(provider, server)


async def test_openai_sdk_call_is_cut_at_the_deadline(
    openai_server: tuple[str, _SilenceableServer],
) -> None:
    url, server = openai_server
    provider = OpenAIProvider(
        api_key="test-key", model="gpt-6-luna", timeout_seconds=_SDK_TIMEOUT_SECONDS
    )
    provider._client = provider._client.with_options(base_url=url)

    await _assert_cut_at_deadline_then_served(provider, server)
