"""Адаптер Anthropic — единственное место импорта SDK `anthropic` (R-5).

Импорт-линтер (контракт 4 pyproject.toml) отлавливает `import anthropic`
где угодно ещё. Одна модель из настроек, без маршрутизации (Non-Goal
Task 0014). SDK-ретраи выключены (`max_retries=0`): ретраи — один
канонический механизм в `service.py`, а не два конкурирующих. Адаптер только
говорит, какой отказ временный (`LlmProviderTransientError`, #409), — по
общей таблице `provider.status_error`.
"""

from __future__ import annotations

import base64
from typing import Any, Final, cast

import anthropic
from anthropic.types import MessageParam, TextBlockParam

from hospitality.ai.gateway.provider import (
    LlmProviderError,
    LlmProviderResult,
    LlmProviderTimeoutError,
    LlmProviderTransientError,
    status_error,
)
from hospitality.ai.gateway.schemas import LlmMessage, LlmRequest, ToolCall

# Модели прайс-листа, у которых мышление включено по умолчанию и выключается
# `thinking: {type: "disabled"}` (#1256; доки Anthropic, страница Thinking, сверено
# 07.12.2026): Sonnet 5 и Haiku 5.5 (у него `disabled` принимается при effort до
# `high`, а адаптер effort не шлёт — умолчание `medium`; страница Effort, сверено
# 09.12.2026). Opus 4.8 и Haiku 4.5 без параметра и так не думают — им
# `LlmRequest.thinking_off` не уходит.
_THINKING_OFF_MODELS: Final = frozenset({"claude-sonnet-5", "claude-haiku-5-5"})


class AnthropicProvider:
    """Боевой адаптер порта `LlmProvider` поверх Messages API Anthropic."""

    name = "anthropic"

    def __init__(self, *, api_key: str, model: str, timeout_seconds: float) -> None:
        # Пустой ключ — ошибка конфигурации окружения: падаем при создании
        # адаптера, а не таймаутом/401 на первом вызове гостя.
        if not api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY is not set: провайдер Anthropic требует ключ "
                "(docs/runbooks/secrets.md); для тестов используйте MockLlmProvider"
            )
        self._model = model
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, timeout=timeout_seconds, max_retries=0
        )

    @property
    def model(self) -> str:
        return self._model

    async def complete(self, request: LlmRequest) -> LlmProviderResult:
        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=request.max_tokens,
                system=_system(request),
                messages=[_message(message) for message in request.messages],
                tools=(
                    [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "input_schema": tool.input_schema,
                        }
                        for tool in request.tools
                    ]
                    if request.tools
                    else anthropic.omit
                ),
                tool_choice=(
                    {"type": "tool", "name": request.forced_tool}
                    if request.forced_tool is not None
                    else anthropic.omit
                ),
                thinking=(
                    {"type": "disabled"}
                    if request.thinking_off and self._model in _THINKING_OFF_MODELS
                    else anthropic.omit
                ),
            )
        # Порядок важен: APITimeoutError — подкласс APIConnectionError/APIError.
        except anthropic.APITimeoutError as error:
            raise LlmProviderTimeoutError(str(error)) from error
        except anthropic.APIError as error:
            raise _port_error(error) from error
        text = "".join(block.text for block in response.content if block.type == "text")
        tool_calls = [
            # block.input типизирован SDK как object, но это всегда JSON-объект.
            ToolCall(id=block.id, name=block.name, arguments=cast("dict[str, Any]", block.input))
            for block in response.content
            if block.type == "tool_use"
        ]
        usage = response.usage
        # У Anthropic `input_tokens` — только остаток после точки кэша; порт несёт
        # весь вход, а доли кэша — отдельно (issue #138).
        cache_creation = usage.cache_creation_input_tokens or 0
        cache_read = usage.cache_read_input_tokens or 0
        return LlmProviderResult(
            text=text,
            # Сконфигурированная модель, а не response.model: стоимость в
            # service.py считается детерминированно по прайс-листу.
            model=self._model,
            input_tokens=usage.input_tokens + cache_creation + cache_read,
            output_tokens=usage.output_tokens,
            cache_creation_input_tokens=cache_creation,
            cache_read_input_tokens=cache_read,
            tool_calls=tool_calls,
            stop_reason=response.stop_reason,
        )


def _port_error(error: anthropic.APIError) -> LlmProviderError:
    """Ошибка SDK → ошибка порта; таймаут отсечён раньше (он подкласс `APIConnectionError`).

    529 у SDK — `OverloadedError`, не подкласс `InternalServerError`: поэтому
    по коду ответа, а не по классу исключения.
    """
    if isinstance(error, anthropic.APIConnectionError):
        return LlmProviderTransientError(str(error), kind="connection")
    if isinstance(error, anthropic.APIStatusError):
        return status_error(str(error), error.status_code, error.response.headers)
    return LlmProviderError(str(error))


def _system(request: LlmRequest) -> str | list[TextBlockParam] | anthropic.Omit:
    """Системная инструкция: строкой, как прежде, или блоками с точкой кэша (issue #138).

    Точка кэша — после `system_cache_prefix`: кэшируется всё до неё, инструменты
    включительно (порядок рендера tools → system → messages). Остаток хода — вторым
    блоком без отметки. Пустой или пробельный остаток API не примет — тогда весь
    `system` одним блоком с отметкой: он целиком стабилен.
    """
    if request.system is None:
        return anthropic.omit
    prefix = request.system_cache_prefix
    if prefix is None:
        return request.system
    rest = request.system[len(prefix) :]
    if not rest.strip():
        prefix, rest = request.system, ""
    blocks: list[TextBlockParam] = [
        {"type": "text", "text": prefix, "cache_control": {"type": "ephemeral"}}
    ]
    if rest:
        blocks.append({"type": "text", "text": rest})
    return blocks


def _message(message: LlmMessage) -> MessageParam:
    """Реплика для Messages API: без картинок — строка, как прежде; с картинками —
    блоки `image` (base64) перед текстом (spec 0049 Р-13)."""
    if not message.images:
        return {"role": message.role, "content": message.content}
    blocks: list[dict[str, Any]] = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image.media_type,
                "data": base64.standard_b64encode(image.data).decode("ascii"),
            },
        }
        for image in message.images
    ]
    blocks.append({"type": "text", "text": message.content})
    return cast("MessageParam", {"role": message.role, "content": blocks})
