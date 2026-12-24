"""Подставная модель нагрузочного стенда (#1753): отвечает через 3–8 с и ничего не стоит.

Переменной, которая включила бы Fake-модель в боевом процессе, нет — и не нужно:
`install()` подменяет фабрику провайдеров шлюза (`providers.build_provider`), и каждый
вызов модели процесса — ход гостя, классификатор подтверждения, перевод для персонала
в воркере — идёт сюда. Ключей провайдеров в контейнерах стенда нет
(`docker-compose.load.yml`), так что промах подмены — ошибка, а не платный вызов.

Ответ выбирается по запросу:
- перевод (`translate_to_staff_v1`, `translate_to_guest_v1`) — тот же текст;
- классификатор подтверждения (`resolve_confirmation`) — «confirm» на «да»;
- в реплике гостя «ЗАЯВКА» и модели предложен `create_service_request` — вызов
  инструмента (гейт P-9 спросит подтверждение);
- иначе — короткий текст по-русски (тот же алфавит, что у гостя: гейт языка ответа
  второй вызов не делает).
"""

from __future__ import annotations

import asyncio
import os
import secrets

from hospitality.ai import translation
from hospitality.ai.gateway import providers
from hospitality.ai.gateway.api import LlmProvider, LlmProviderResult, LlmRequest, ToolCall
from hospitality.ai.prompts import load_prompt

_rng = secrets.SystemRandom()  # разброс нагрузки, не секрет: модуль random линтер (S311) не пускает
DELAY_MIN = float(os.environ.get("LOAD_LLM_DELAY_MIN_SECONDS", "3"))
DELAY_MAX = float(os.environ.get("LOAD_LLM_DELAY_MAX_SECONDS", "8"))
_STAFF_TRANSLATION = load_prompt(translation.STAFF_TRANSLATION_PROMPT_NAME)
_GUEST_TRANSLATION = load_prompt(translation.GUEST_TRANSLATION_PROMPT_NAME).split("{")[0]


class DelayedFakeModel:
    """Fake-адаптер порта `LlmProvider` с задержкой живой модели; вызовы не копит."""

    name = "mock"

    def __init__(self, model: str) -> None:
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    async def complete(self, request: LlmRequest) -> LlmProviderResult:
        await asyncio.sleep(_rng.uniform(DELAY_MIN, DELAY_MAX))
        said = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
        calls = _tool_calls(request, said)
        return LlmProviderResult(
            text="" if calls else _text(request, said),
            model=self._model,
            input_tokens=200,
            output_tokens=100,
            tool_calls=calls,
            stop_reason="tool_use" if calls else "end_turn",
        )


def _text(request: LlmRequest, said: str) -> str:
    system = request.system or ""
    if system == _STAFF_TRANSLATION or system.startswith(_GUEST_TRANSLATION):
        return said
    return "Здравствуйте! Чем могу помочь?"


def _tool_calls(request: LlmRequest, said: str) -> list[ToolCall]:
    if request.forced_tool == "resolve_confirmation":
        decision = "confirm" if said.strip().lower().startswith("да") else "other"
        return [
            ToolCall(
                id="toolu_load_verdict",
                name="resolve_confirmation",
                arguments={"decision": decision, "reply": "Готово, передаю."},
            )
        ]
    if "ЗАЯВКА" in said and any(tool.name == "create_service_request" for tool in request.tools):
        return [
            ToolCall(
                id="toolu_load_request",
                name="create_service_request",
                arguments={
                    "category_key": "housekeeping",
                    "summary": said.replace("ЗАЯВКА", "").strip()[:200],
                    "confirmation_question": "Оформить заявку?",
                    "guest_language": "ru",
                },
            )
        ]
    return []


def _build(model: str) -> LlmProvider:
    return DelayedFakeModel(model)


def install() -> None:
    """Каждый провайдер процесса — подставной; до первого вызова модели."""
    providers.build_provider = _build
    providers.provider_for_model.cache_clear()
