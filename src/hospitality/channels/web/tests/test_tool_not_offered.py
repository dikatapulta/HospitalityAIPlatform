"""Веб-гость в режиме «только консультации»: невыданный инструмент заявки не создаёт (sec#32).

Модель позвала создание заявки, которого ход ей не выдавал, — заявки нет, а
обещание «передаю персоналу» заменено на «позвоните на ресепшен»: у гостевой
копии без бота и без службы эскалаций позвать некого (spec 0051). Путь
оркестратора — `ai/tests/test_offered_tools.py`.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider, ToolCall
from hospitality.app import create_app
from hospitality.channels.common.guest_turn import no_staff_reply
from hospitality.channels.web.router import get_web_llm_provider
from hospitality.channels.web.tests.conftest import RECEPTION_PHONE, ROOM, WebHotel
from hospitality.modules.requests import api as requests_api
from hospitality.shared.config import get_settings
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

BASE = f"/g/demo-hotel/{ROOM}"


async def test_urgent_request_not_offered_gives_reception_reply(
    web_hotel: WebHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_limits = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_limits)
    monkeypatch.setenv("TELEGRAM_STAFF_CHAT_ID", "")
    get_settings.cache_clear()
    urgent = ToolCall(
        id="toolu_urgent",
        name="create_service_request",
        arguments={
            "category_key": "housekeeping",
            "summary": "течёт вода",
            "room_number": "999",
            "confirmation_question": "Оформить?",
            "guest_language": "ru",
            "is_urgent": True,
        },
    )
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[urgent])])
    app = create_app()
    app.dependency_overrides[get_web_llm_provider] = lambda: provider
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        bound = await client.post(f"{BASE}/session", json={"code": web_hotel.access_code})
        assert bound.status_code == 200, bound.text
        response = await client.post(
            f"{BASE}/messages",
            json={"text": "течёт вода с потолка", "client_message_id": str(uuid.uuid4())},
        )
    get_settings.cache_clear()
    with tenant_context(web_hotel.tenant_id):
        total = (await requests_api.list_requests(limit=1, offset=0)).total

    assert response.status_code == 200, response.text
    assert response.json()["replies"] == [no_staff_reply(RECEPTION_PHONE, None)]
    assert total == 0
    assert len(provider.calls) == 1  # ход модели один, повторов и подмен нет
