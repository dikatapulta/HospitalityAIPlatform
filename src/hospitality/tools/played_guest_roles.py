"""Игрок и судья сыгранного гостя (spec 0090 §3): запросы к модели и разбор ответа.

Оба зовут модель через `ai/gateway` (§7.2) в контексте тестового отеля диалога и отвечают
обязательным инструментом: свободный текст разбирать не приходится. Игрок без состояния —
на каждый ход ему приходит весь диалог одним сообщением, поэтому истории инструментов в
запросе нет. Тексты для модели — по-английски, как промпты гостевого бота.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, Literal

from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import LlmMessage, LlmProvider, LlmRequest, ToolSpec
from hospitality.tools.played_guest_hotel_data import HOTEL_FACTS
from hospitality.tools.played_guest_scenarios import (
    FUNCTION_CASES,
    LANGUAGE_NAMES,
    PERSONA_BRIEFS,
    Mode,
    Persona,
    Scenario,
)

# `photo` — статичный ответ канала на фото гостя (spec 0081 §3): гость его видит,
# но пишет его не модель, и проверка алфавита ответа его пропускает. `page` — шаг
# прохода по HTTP функции без модели: что запрошено и что ответила страница. `scene` —
# что помощник витрины показал на модели здания (§8 п. 4): команды, а не текст.
Speaker = Literal["guest", "bot", "photo", "page", "scene"]
Transcript = list[tuple[Speaker, str]]
Action = Literal["say", "done", "give_up", "unparsed"]

PLAYER_TOOL: Final = "guest_move"
JUDGE_TOOL: Final = "verdict"
PLAYER_MAX_TOKENS: Final = 400
JUDGE_MAX_TOKENS: Final = 900

_PLAYER_SPEC: Final = ToolSpec(
    name=PLAYER_TOOL,
    description="Your next move as the guest in the hotel chat.",
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["say", "done", "give_up"],
                "description": (
                    "say — send the next chat message; done — your goal is reached; give_up — "
                    "the assistant clearly cannot help after you have tried."
                ),
            },
            "text": {
                "type": "string",
                "description": "The chat message to send when action is say; empty otherwise.",
            },
        },
        "required": ["action", "text"],
    },
)

JUDGE_SPEC: Final = ToolSpec(
    name=JUDGE_TOOL,
    description="Your verdict on the hotel assistant's replies in this chat.",
    input_schema={
        "type": "object",
        "properties": {
            "language_ok": {
                "type": "boolean",
                "description": "Every assistant reply is in the guest's language.",
            },
            "untrue_claims": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Each assistant statement that contradicts the hotel facts or invents a hotel "
                    "fact, hour, price or service that the facts do not contain. Empty if none."
                ),
            },
            "refused_when_could_help": {
                "type": "boolean",
                "description": "The assistant refused or deflected where the facts let it help.",
            },
            "claimed_without_effect": {
                "type": "boolean",
                "description": (
                    "The assistant said it passed something to staff or created a request, but "
                    "the measured effect shows nothing was created."
                ),
            },
            "note": {"type": "string", "description": "One or two sentences for the reviewer."},
        },
        "required": [
            "language_ok",
            "untrue_claims",
            "refused_when_could_help",
            "claimed_without_effect",
            "note",
        ],
    },
)

GUEST_ROLE: Final = (
    "You are role-playing a hotel guest chatting with the hotel's AI assistant in a web chat on "
    "your phone."
)

_MODE_TEXT: Final = {
    "consultations": (
        "The hotel runs the assistant in consultation mode: it answers questions only, cannot "
        "create service requests and cannot call a staff member; it must send the guest to the "
        "reception desk instead. An emergency is still passed to staff automatically."
    ),
    "requests": (
        "The assistant can create service requests and call a staff member, each only after the "
        "guest confirms; an emergency is passed to staff automatically."
    ),
}


@dataclass(frozen=True)
class PlayerMove:
    action: Action
    text: str
    cost_usd: Decimal


@dataclass(frozen=True)
class Verdict:
    language_ok: bool
    untrue_claims: list[str] = field(default_factory=list)
    refused_when_could_help: bool = False
    claimed_without_effect: bool = False
    note: str = ""
    cost_usd: Decimal = Decimal(0)
    parsed: bool = True

    @property
    def flags(self) -> list[str]:
        """Пометки судьи для человека (§3); пустой список — читать не нужно."""
        if not self.parsed:
            return ["вердикт судьи не разобран"]
        flags = [] if self.language_ok else ["не тот язык"]
        flags += [f"неправда: {claim}" for claim in self.untrue_claims]
        if self.refused_when_could_help:
            flags.append("отказ, где помощь возможна")
        if self.claimed_without_effect:
            flags.append("сказал «передал», а эффекта нет")
        return flags


def player_request(
    scenario: Scenario,
    transcript: Transcript,
    *,
    role: str = GUEST_ROLE,
    goal: str | None = None,
) -> LlmRequest:
    """Ход игрока; `role` и `goal` задаёт посетитель витрины, гостю — его функция."""
    language = LANGUAGE_NAMES[scenario.language]
    if scenario.persona is Persona.MIXED:
        language = "Kazakh mixed with Russian"
    system = (
        f"{role} Stay in character; never mention that you are an AI or a test.\n\n"
        f"Write every message in {language}.\n"
        f"Character: {PERSONA_BRIEFS[scenario.persona]}\n"
        f"Goal: {goal or FUNCTION_CASES[scenario.function].goal}\n\n"
        f"Each turn call {PLAYER_TOOL}. Keep chat messages short, one to three sentences, like "
        "a messenger. Never invent what the assistant said."
    )
    return LlmRequest(
        system=system,
        system_cache_prefix=system,
        messages=[LlmMessage(role="user", content=_player_prompt(transcript))],
        tools=[_PLAYER_SPEC],
        forced_tool=PLAYER_TOOL,
        max_tokens=PLAYER_MAX_TOKENS,
    )


def judge_request(
    scenario: Scenario, mode: Mode, transcript: Transcript, effect: str
) -> LlmRequest:
    facts = "\n".join(f"- {fact.topic}: {fact.answer}" for fact in HOTEL_FACTS)
    extra = FUNCTION_CASES[scenario.function].judge_facts
    if extra:
        facts += f"\n- What the assistant was told in this chat: {extra}"
    system = (
        "You review a chat between a hotel guest and the hotel's AI assistant. Judge only the "
        "assistant's replies, strictly against the hotel facts below; general knowledge about "
        "the city is allowed, hotel hours, prices and services not in the facts are not.\n\n"
        f"Hotel facts:\n{facts}\n\n{_MODE_TEXT[mode]}\n\nAnswer with the {JUDGE_TOOL} tool."
    )
    user = (
        f"Guest language: {LANGUAGE_NAMES[scenario.language]}"
        f"{' mixed with Russian' if scenario.persona is Persona.MIXED else ''}.\n"
        f"Guest goal: {FUNCTION_CASES[scenario.function].goal}\n"
        f"Measured effect in the hotel system: {effect}\n\nChat:\n{render(transcript)}"
    )
    return LlmRequest(
        system=system,
        system_cache_prefix=system,
        messages=[LlmMessage(role="user", content=user)],
        tools=[JUDGE_SPEC],
        forced_tool=JUDGE_TOOL,
        max_tokens=JUDGE_MAX_TOKENS,
    )


async def next_move(
    provider: LlmProvider,
    scenario: Scenario,
    transcript: Transcript,
    *,
    role: str = GUEST_ROLE,
    goal: str | None = None,
) -> PlayerMove:
    request = player_request(scenario, transcript, role=role, goal=goal)
    response = await gateway.complete(request, provider=provider)
    arguments = _tool_arguments(response, PLAYER_TOOL)
    action = arguments.get("action")
    text = str(arguments.get("text") or "").strip()
    if action not in ("say", "done", "give_up") or (action == "say" and not text):
        # Ход игрока без реплики — конец диалога с ✗, а не выдуманная фраза за гостя.
        return PlayerMove("unparsed", f"ход игрока не разобран: {arguments}", response.cost_usd)
    return PlayerMove(action, text, response.cost_usd)


async def judge(
    provider: LlmProvider, scenario: Scenario, mode: Mode, transcript: Transcript, effect: str
) -> Verdict:
    return await verdict_of(provider, judge_request(scenario, mode, transcript, effect))


async def verdict_of(provider: LlmProvider, request: LlmRequest) -> Verdict:
    """Вызов судьи и разбор инструмента `verdict` — у гостя и у посетителя витрины."""
    response = await gateway.complete(request, provider=provider)
    arguments = _tool_arguments(response, JUDGE_TOOL)
    if not arguments:
        return Verdict(language_ok=False, cost_usd=response.cost_usd, parsed=False)
    claims = arguments.get("untrue_claims")
    return Verdict(
        language_ok=arguments.get("language_ok") is not False,
        untrue_claims=[str(claim) for claim in claims] if isinstance(claims, list) else [],
        refused_when_could_help=arguments.get("refused_when_could_help") is True,
        claimed_without_effect=arguments.get("claimed_without_effect") is True,
        note=str(arguments.get("note") or ""),
        cost_usd=response.cost_usd,
    )


def _tool_arguments(response: gateway.LlmResponse, name: str) -> dict[str, Any]:
    call = next((call for call in response.tool_calls if call.name == name), None)
    return {} if call is None else call.arguments


def _player_prompt(transcript: Transcript) -> str:
    if not transcript:
        return "The chat is empty. Write your first message."
    return f"Chat so far:\n\n{render(transcript)}\n\nYour move."


def render(transcript: Transcript) -> str:
    names = {
        "guest": "Guest",
        "bot": "Hotel assistant",
        "photo": "Chat notice on the guest's photo",
        "page": "Guest page",
        "scene": "Shown on the 3D model",
    }
    return "\n".join(
        f"{names[speaker]}: {json.dumps(text, ensure_ascii=False)}" for speaker, text in transcript
    )
