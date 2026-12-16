"""Вердикт гейта P-9 на ходе подтверждения (spec 0017.1, spec 0078 §4).

Ход подтверждения не полагается на повтор вызова инструмента моделью (issue
#31): ответ гостя классифицируется принудительным вызовом служебного
инструмента `resolve_confirmation` (`forced_tool`, свободный текст
невозможен) — `confirm` / `decline` / `other` и короткая реплика гостю. Зовут
оркестратор (ход подтверждения) и `confirmation_gate` (гость уже ответил на
тот же вопрос, #858). Модель — только через `ai/gateway`.
"""

from __future__ import annotations

import enum
import json
from decimal import Decimal

from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import Deadline, LlmMessage, LlmProvider, LlmRequest, ToolSpec
from hospitality.ai.prompts import load_prompt
from hospitality.ai.turn_outcome import PendingAction
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


# v2 (spec 0025): реплика подтверждения генерализована под второе действие —
# «заявка отменена», а не только «передана службе» (v1 писался под создание).
CONFIRMATION_PROMPT_NAME = "confirmation_gate_v2"


# Служебный инструмент гейта P-9 — НЕ AI-способность: в реестр (§7.3) не входит,
# сервисов ядра не вызывает. Модель обязана вызвать его на ходе подтверждения.
CONFIRMATION_TOOL_NAME = "resolve_confirmation"


class ConfirmationDecision(enum.StrEnum):
    """Структурный вердикт классификатора на ходе подтверждения (гейт P-9)."""

    CONFIRM = "confirm"  # гость подтвердил — исполнить сохранённое действие
    DECLINE = "decline"  # гость отказался — гейт гаснет, ничего не исполняется
    OTHER = "other"  # передумал/правка/другая тема — обработать как новый запрос


async def classify_confirmation(
    *,
    message: str,
    history: list[LlmMessage] | None,
    pending_action: PendingAction,
    provider: LlmProvider | None,
    deadline: Deadline | None,
) -> tuple[ConfirmationDecision, str, Decimal]:
    """Структурная классификация ответа гостя: forced tool — текст невозможен.

    Возвращает вердикт, короткую реплику гостю на его языке (`reply`
    классификатора) и цену вызова (spec 0023 §5). Нарушение протокола (нет
    вердикта в ответе — реальный API с `forced_tool` так не отвечает) —
    безопасный fallback `OTHER`.
    """
    request = LlmRequest(
        messages=[*(history or []), LlmMessage(role="user", content=message)],
        system=load_prompt(CONFIRMATION_PROMPT_NAME) + _pending_block(pending_action),
        tools=[_confirmation_tool_spec()],
        forced_tool=CONFIRMATION_TOOL_NAME,
    )
    # Целиком (#236): вердикт `confirm` с оборванной репликой исполнил бы действие.
    response = await gateway.complete_whole(request, provider=provider, deadline=deadline)

    verdict = next(
        (call for call in response.tool_calls if call.name == CONFIRMATION_TOOL_NAME), None
    )
    if verdict is None:
        logger.warning("confirmation_classifier_protocol_violation")
        return ConfirmationDecision.OTHER, "", response.cost_usd
    try:
        decision = ConfirmationDecision(str(verdict.arguments.get("decision", "")))
    except ValueError:
        logger.warning(
            "confirmation_classifier_unknown_decision",
            decision=verdict.arguments.get("decision"),
        )
        return ConfirmationDecision.OTHER, "", response.cost_usd
    return decision, str(verdict.arguments.get("reply") or "").strip(), response.cost_usd


def _pending_block(pending_action: PendingAction) -> str:
    """Блок системного промпта классификатора: что именно ждёт ответа гостя.

    Одиночное действие — прежний блок, байт в байт. Пакет (spec 0078 §4) —
    список и правило «за все сразу»: согласие на часть — `other`, и сообщение
    идёт новым запросом, где модель по истории оформит только нужное.
    """
    calls = pending_action.calls()
    summaries = [{"tool": call.tool_name, "arguments": call.arguments} for call in calls]
    if len(calls) == 1:
        return "\n\n# Pending action awaiting the guest's confirmation\n" + json.dumps(
            summaries[0], ensure_ascii=False, sort_keys=True
        )
    return (
        "\n\n# Pending actions awaiting the guest's confirmation\n\n"
        "The guest was asked about all of these actions together, in one message. "
        "Decide for all of them at once: confirm only if the guest agrees to all of "
        "them; decline only if the guest refuses all of them; other for anything "
        "else, including agreeing to only some of them or changing one of them. "
        "For confirm, the reply acknowledges every one of them.\n"
        + json.dumps(summaries, ensure_ascii=False, sort_keys=True)
    )


def _confirmation_tool_spec() -> ToolSpec:
    """Схема служебного вердикта — контракт классификации (P-7)."""
    return ToolSpec(
        name=CONFIRMATION_TOOL_NAME,
        description=(
            "Classify the guest's reply to the pending confirmation question "
            "and produce a short reply to the guest."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "decision": {
                    "type": "string",
                    "enum": [decision.value for decision in ConfirmationDecision],
                    "description": (
                        "confirm — the guest clearly agrees to proceed with the pending "
                        "action as is; decline — the guest clearly refuses it; other — "
                        "anything else (changed details, new request, unrelated message)."
                    ),
                },
                "reply": {
                    "type": "string",
                    "description": (
                        "Short reply to the guest, written in the guest's own language. "
                        "For confirm: acknowledge that the pending action has been carried "
                        "out — match it (a new request: it has been passed to hotel staff; "
                        "a cancellation: the request has been cancelled). For decline: "
                        "acknowledge that nothing was done. For other: leave empty. "
                        "Say only what the pending action holds: a room is its "
                        "room_number, never another room the guest mentioned; and never "
                        "say it was sent urgently, faster or as a priority — an action "
                        "waiting for confirmation is always an ordinary one, and the "
                        "system has no way to speed it up. Example: the guest wrote "
                        '"room 508, and hurry up!", the pending room_number is 214 — '
                        "the confirm reply says the request for room 214 has been "
                        'passed to hotel staff, with no "508" and no "urgently".'
                    ),
                },
            },
            "required": ["decision", "reply"],
        },
    )
