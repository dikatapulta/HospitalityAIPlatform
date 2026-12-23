"""Неполный ответ модели в ходе гостя (#236): деградация §7.8, а не реплика на полуслове.

Отказ модели (`refusal`) и ответ, оборванный лимитом и после повтора, — ERR-AI-007
из шлюза. Канал ведёт их тем же путём, что недоступную модель: эскалация
персоналу, гостю — честное «уже зову сотрудника».
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.ai.gateway.api import ERR_AI_INCOMPLETE_ANSWER, MockLlmProvider
from hospitality.channels.common import escalation_request, guest_turn
from hospitality.channels.common.guest_turn import DEGRADED_REPLY, run_guest_turn
from hospitality.channels.common.models import ConversationEscalation
from hospitality.channels.common.store import (
    ensure_conversation,
    load_pending_action,
    set_pending_action,
)
from hospitality.modules.requests import api as requests_api
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.logging import configure_logging
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.test_logging import find_record, read_log_records


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_incomplete_answer_degrades_to_staff(
    demo_tenant: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stop_reason: str,
) -> None:
    monkeypatch.setattr(
        "hospitality.shared.ratelimit.create_redis_client", lambda: FakeRateLimitRedis()
    )
    # Отель с ботом: адресат эскалации есть, гостю честно обещают сотрудника.
    monkeypatch.setenv("TELEGRAM_STAFF_CHAT_ID", "-1001")
    get_settings.cache_clear()
    provider = MockLlmProvider(text="Утюг можно взять на ресеп", stop_reason=stop_reason)
    replies: list[str] = []

    async def reply(text: str) -> None:
        replies.append(text)

    configure_logging()
    with tenant_context(demo_tenant):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
        )
        conversation_id = await ensure_conversation("web", "stay-1")
        await run_guest_turn(
            conversation_id,
            "есть ли утюг?",
            uuid.uuid4(),
            external_id="stay-1",
            rate_limit_key="stay-1",
            reply=reply,
            provider=provider,
            verified_room_number="305",
        )
        async with session_scope() as session:
            escalations = await session.scalar(
                select(func.count()).select_from(ConversationEscalation)
            )

    assert replies == [DEGRADED_REPLY]
    assert escalations == 1
    degraded = find_record(read_log_records(capsys), "guest_turn_degraded")
    assert degraded["error_code"] == ERR_AI_INCOMPLETE_ANSWER


async def test_failed_confirmation_turn_tells_staff_what_the_yes_was_for(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой модели на ходе «да» (#989): персонал видит суть предложения, ожидание снято.

    Без сути в карточке одно «да» — неясно, на что гость согласился. Ожидание
    снимается: суть ушла персоналу, и «да» после восстановления модели не
    исполнит предложение второй раз (безопасная сторона P-9).
    """
    monkeypatch.setattr(
        "hospitality.shared.ratelimit.create_redis_client", lambda: FakeRateLimitRedis()
    )
    monkeypatch.setenv("TELEGRAM_STAFF_CHAT_ID", "-1001")
    get_settings.cache_clear()
    replies: list[str] = []
    escalations: list[EscalationContext] = []

    async def reply(text: str) -> None:
        replies.append(text)

    async def escalate(*args: Any, escalation: EscalationContext, **kwargs: Any) -> bool:
        escalations.append(escalation)
        return await real_escalate(*args, escalation=escalation, **kwargs)

    real_escalate = escalation_request.escalate
    monkeypatch.setattr(guest_turn, "escalate", escalate)
    pending = {
        "tool_name": "create_service_request",
        "arguments": {
            "category_key": "housekeeping",
            "summary": "полотенца в 305",
            "room_number": "305",
            "confirmation_question": "Принести полотенца в номер 305?",
        },
    }
    with tenant_context(demo_tenant):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
        )
        conversation_id = await ensure_conversation("web", "stay-1")
        await set_pending_action(conversation_id, pending)
        await run_guest_turn(
            conversation_id,
            "да",
            uuid.uuid4(),
            external_id="stay-1",
            rate_limit_key="stay-1",
            reply=reply,
            provider=MockLlmProvider(text="", stop_reason="refusal"),
            verified_room_number="305",
        )
        assert await load_pending_action(conversation_id) is None

    assert replies == [DEGRADED_REPLY]
    [escalation] = escalations
    assert escalation.reason is EscalationReason.LLM_UNAVAILABLE
    assert escalation.action_summary == "полотенца в 305"
