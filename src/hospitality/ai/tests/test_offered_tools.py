"""Исполняется только инструмент, выданный модели на этом ходу (sec#32).

Провайдер имя вызова по списку `tools` не сверяет: инструмент, выключенный
флагом или не выданный ходу, модель может позвать и сама. Такой вызов идёт
путём `unknown_tool` — ничего не исполняется, ход — эскалация; у отеля без
службы эскалаций канал заменяет её на «позвоните на ресепшен» (spec 0051,
`channels/web/tests/test_tool_not_offered.py`). Умолчание тестов — режим
«только консультации» (`ENABLE_SERVICE_REQUESTS=false`).
"""

from __future__ import annotations

import uuid
from typing import Any

from hospitality.ai import action_execution, orchestrator, unanswered_question
from hospitality.ai.escalation import EscalationReason
from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider, ToolCall
from hospitality.ai.orchestrator import OrchestratorTurn, PendingAction, TurnKind
from hospitality.ai.tools.base import ActiveRequest
from hospitality.modules.requests import api as requests_api
from hospitality.shared.tenancy import tenant_context

_CREATE = "create_service_request"


def _create_arguments(*, urgent: bool) -> dict[str, Any]:
    return {
        "category_key": "engineering",
        "summary": "течёт вода с потолка",
        "room_number": "305",
        "confirmation_question": "Оформить заявку инженерной службе?",
        "guest_language": "ru",
        "is_urgent": urgent,
    }


def _call(name: str, arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id=f"toolu_{name}", name=name, arguments=arguments)


async def _request_total() -> int:
    return (await requests_api.list_requests(limit=1, offset=0)).total


def _assert_refused(turn: OrchestratorTurn, tool_name: str) -> None:
    assert turn.kind is TurnKind.NEEDS_HUMAN
    assert turn.pending_action is None
    assert turn.created_request_ids == ()
    assert turn.reply_text == action_execution._ESCALATION_TEXT
    assert turn.escalation is not None
    assert turn.escalation.reason is EscalationReason.UNKNOWN_TOOL
    assert turn.escalation.error_code == "ERR-AI-004"
    assert turn.escalation.tool_name == tool_name


async def test_urgent_request_not_offered_is_not_created(demo_tenant: uuid.UUID) -> None:
    """Срочная заявка снимает гейт (ADR-018) — без сверки она создавалась бы сразу."""
    call = _call(_CREATE, _create_arguments(urgent=True))
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[call])])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(
            message="течёт вода", verified_room_number="305", provider=provider
        )
        total = await _request_total()

    assert [tool.name for tool in provider.calls[0].tools] == [
        unanswered_question.UNANSWERED_QUESTION_TOOL_NAME
    ]
    _assert_refused(turn, _CREATE)
    assert total == 0


async def test_plain_request_not_offered_arms_no_gate(demo_tenant: uuid.UUID) -> None:
    call = _call(_CREATE, _create_arguments(urgent=False))
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[call])])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(message="уберите номер", provider=provider)
        total = await _request_total()

    _assert_refused(turn, _CREATE)
    assert total == 0


async def test_staff_call_not_offered_is_not_a_staff_request(demo_tenant: uuid.UUID) -> None:
    """Без флага позвать некого: вызов `escalate_to_staff` — не просьба гостя о человеке."""
    call = _call("escalate_to_staff", {"summary": "гость просит менеджера"})
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[call])])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(message="позовите менеджера", provider=provider)

    _assert_refused(turn, "escalate_to_staff")


async def test_cancel_without_open_requests_is_not_offered(demo_tenant: uuid.UUID) -> None:
    """Пустой снапшот диалога — инструмента отмены у хода нет, чужая заявка не тронута."""
    with tenant_context(demo_tenant):
        category = next(c for c in await requests_api.list_categories() if c.key == "housekeeping")
        foreign = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category.id,
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary="чужая заявка",
            )
        )
        call = _call("cancel_service_request", {"request_id": str(foreign.id)})
        provider = ScriptedLlmProvider([MockTurn(tool_calls=[call])])
        turn = await orchestrator.handle_message(
            message="отмените заявку", active_requests=[], provider=provider
        )
        untouched = await requests_api.get_request(foreign.id)

    _assert_refused(turn, "cancel_service_request")
    assert untouched.status is requests_api.RequestStatus.NEW


async def test_stored_action_is_checked_again_on_yes(demo_tenant: uuid.UUID) -> None:
    """Вопрос задан при включённых заявках, «да» пришло после выключения флага:
    сохранённое действие (и весь его пакет) не исполняется."""
    stored = PendingAction(
        tool_name=_CREATE,
        arguments=_create_arguments(urgent=False),
        more=(PendingAction(tool_name=_CREATE, arguments=_create_arguments(urgent=False)),),
    )
    verdict = _call("resolve_confirmation", {"decision": "confirm", "reply": "Готово."})
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[verdict])])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(
            message="да",
            pending_action=stored,
            active_requests=[
                ActiveRequest(
                    id=uuid.uuid4(),
                    status=requests_api.RequestStatus.NEW,
                    summary="полотенца",
                    daily_number=1,
                )
            ],
            provider=provider,
        )
        total = await _request_total()

    _assert_refused(turn, _CREATE)
    assert total == 0


async def test_not_offered_call_keeps_the_unanswered_question(demo_tenant: uuid.UUID) -> None:
    """Сигнал «факта нет» рядом с невыданным вызовом — строка справочника есть (spec 0036 §6)."""
    signal = _call(
        unanswered_question.UNANSWERED_QUESTION_TOOL_NAME,
        {"question": "есть ли в номере утюг", "reply_to_guest": "Этого нет в справке."},
    )
    call = _call(_CREATE, _create_arguments(urgent=True))
    provider = ScriptedLlmProvider([MockTurn(tool_calls=[signal, call])])
    with tenant_context(demo_tenant):
        turn = await orchestrator.handle_message(message="утюг и течёт вода", provider=provider)
        total = await _request_total()

    _assert_refused(turn, _CREATE)
    assert turn.unanswered_question == "есть ли в номере утюг"
    assert total == 0
