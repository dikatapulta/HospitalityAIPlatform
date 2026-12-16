"""Режим заявок: гостю — только комната кода входа и никаких «ускорить» (#1325).

Прогон 07.12 (PR #1310): гость написал «Room 312», бот после «да» ответил «passed …
for room 312», а заявка ушла в комнату кода входа. Реплику после «да» пишет классификатор
гейта по аргументам `pending_action` — поэтому комната привязки встаёт в них до гейта.
Раздражённому гостю бот писал «отправил ускоренно» при обычной заявке — запрет стоит
в описаниях полей, из которых гость читает вопрос и ответ.
"""

from __future__ import annotations

import uuid

from hospitality.ai import confirmation_classifier, orchestrator
from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider, ToolCall
from hospitality.ai.orchestrator import TurnKind
from hospitality.ai.tools import create_service_request
from hospitality.ai.tools.base import ToolTurnContext
from hospitality.modules.requests import api as requests_api
from hospitality.shared.tenancy import tenant_context

_TOWELS = ToolCall(
    id="toolu_towels",
    name="create_service_request",
    arguments={
        "guest_language": "en",
        "category_key": "housekeeping",
        "summary": "two towels",
        "room_number": "508",
        "confirmation_question": "Shall I ask housekeeping to bring two towels?",
    },
)
_CONFIRM = ToolCall(
    id="toolu_verdict",
    name="resolve_confirmation",
    arguments={"decision": "confirm", "reply": "Passed to housekeeping."},
)


async def test_gate_and_classifier_see_the_verified_room_not_the_typed_one(
    demo_tenant: uuid.UUID, service_requests_enabled: None
) -> None:
    provider = ScriptedLlmProvider(
        [MockTurn(tool_calls=[_TOWELS]), MockTurn(tool_calls=[_CONFIRM])]
    )
    with tenant_context(demo_tenant):
        proposal = await orchestrator.handle_message(
            message="Room 508 here — could you bring two towels?",
            verified_room_number="7184",
            provider=provider,
        )
        assert proposal.kind is TurnKind.AWAITING_CONFIRMATION
        assert proposal.pending_action is not None
        assert proposal.pending_action.arguments["room_number"] == "7184"

        done = await orchestrator.handle_message(
            message="yes",
            pending_action=proposal.pending_action,
            verified_room_number="7184",
            provider=provider,
        )
        assert done.kind is TurnKind.ACTION_DONE
        page = await requests_api.list_requests(limit=10, offset=0)

    classifier_system = provider.calls[1].system or ""
    assert '"room_number": "7184"' in classifier_system
    assert "508" not in classifier_system
    (request,) = page.items
    assert request.room_number == "7184"


async def test_without_verified_room_the_named_room_stays(demo_tenant: uuid.UUID) -> None:
    """Telegram: привязки нет, комнату гость называет сам."""
    with tenant_context(demo_tenant):
        prepared = await create_service_request.prepare(dict(_TOWELS.arguments), ToolTurnContext())

    assert prepared.arguments["room_number"] == "508"


async def test_requests_mode_room_block_names_only_the_verified_room(
    demo_tenant: uuid.UUID, service_requests_enabled: None
) -> None:
    provider = ScriptedLlmProvider([MockTurn(text="Hello!")])
    with tenant_context(demo_tenant):
        await orchestrator.handle_message(
            message="hi", verified_room_number="7184", provider=provider
        )

    block = (provider.calls[0].system or "").split("# Guest's verified room", 1)[1]
    assert "Whenever you name a room to the guest" in block
    assert "bring two towels to room 7184?" in block


def test_no_speed_up_promise_in_question_or_classifier_reply() -> None:
    question = create_service_request.build_spec(["housekeeping"]).input_schema["properties"][
        "confirmation_question"
    ]["description"]
    reply = confirmation_classifier._confirmation_tool_spec().input_schema["properties"]["reply"][
        "description"
    ]

    assert "Never promise to send it urgently, faster or as a priority" in question
    assert "never say it was sent urgently, faster or as a priority" in reply
    assert "a room is its room_number, never another room the guest mentioned" in reply
