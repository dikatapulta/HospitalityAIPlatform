"""Pydantic-схемы границ AI Gateway (Task 0014/0015, FOUNDATION §7.2, R-6).

`LlmRequest` — то, что вызывающая сторона (оркестратор, Task 0015) хочет
сказать модели; `LlmResponse` — ответ плюс учётные данные вызова (токены,
стоимость, latency, хэш промпта), уже записанные в `LlmCallLog`.

Инструменты (Task 0015, §7.3): `ToolSpec` — объявление инструмента для модели
(имя, описание, JSON Schema входа); `ToolCall` — запрос модели вызвать
инструмент. Класс подтверждения (P-9) здесь НЕ живёт: это свойство инструмента
в `ai/tools`, оркестратор читает его отдельно. Gateway несёт только то, что
нужно провайдеру.
"""

from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.ai.gateway.purposes import LlmPurpose

# Уровни `output_config.effort`, которые шлюз ставит сам (#1256).
LlmEffort = Literal["low", "medium", "high"]


class LlmImage(BaseModel):
    """Картинка во входе модели (spec 0049 Р-13): тип и байты.

    Байты не сериализуются (`exclude`): в хэш промпта и в оценку резерва идёт
    только `sha256`, а в журнал и логи — ничего. Картинки умеет только адаптер
    из `IMAGE_PROVIDERS` прайс-листа.
    """

    model_config = ConfigDict(frozen=True)

    media_type: Literal["image/jpeg", "image/png", "image/webp"]
    data: bytes = Field(min_length=1, exclude=True, repr=False)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


class LlmMessage(BaseModel):
    """Одна реплика диалога. Роли — как в Messages API Anthropic.

    `images` — картинки перед текстом реплики (spec 0049 Р-13). Из сериализации
    исключены: у запроса без картинок хэш промпта прежний (`service._request_payload`).
    """

    role: Literal["user", "assistant"]
    content: str
    images: list[LlmImage] = Field(default_factory=list, exclude=True)


class ToolSpec(BaseModel):
    """Объявление инструмента для модели (§7.3, провайдер-facing).

    `input_schema` — JSON Schema аргументов; строится вызывающей стороной на
    запросе (например, `enum` доступных категорий тенанта), поэтому не хранится
    статически.
    """

    name: str
    description: str
    input_schema: dict[str, Any]


class ToolCall(BaseModel):
    """Запрос модели вызвать инструмент (блок `tool_use` ответа Anthropic)."""

    id: str
    name: str
    arguments: dict[str, Any]


class LlmRequest(BaseModel):
    """Запрос к LLM. Системная инструкция отделена от реплик (§7.6:
    системные инструкции и пользовательский контент строго разделены)."""

    messages: list[LlmMessage] = Field(min_length=1)
    system: str | None = None
    # Начало `system`, которое не меняется от хода к ходу (issue #138): адаптер
    # Anthropic ставит после него точку кэша, и инструменты вместе с этим началом
    # следующий вызов читает из кэша по 0,1× цены входа. Всё, что меняется каждый
    # ход (комната, заявки), обязано лежать после него, иначе кэш промахивается
    # всегда и каждая запись стоит 1,25×. Модель видит тот же текст `system`, поэтому
    # в prompt_hash поле не входит. None — без кэша, как раньше.
    system_cache_prefix: str | None = None
    max_tokens: int = Field(default=1024, gt=0)
    # Сколько модели думать (`output_config.effort` Anthropic). None — умолчание
    # модели: у Sonnet 5 без параметра `thinking` это адаптивное мышление с effort
    # `high`, и его токены идут в тот же `max_tokens` (#1256). Ставит повтор
    # `complete_whole`; адаптер шлёт поле только модели, которая его принимает.
    # В prompt_hash не входит, как и `max_tokens`: текст для модели тот же.
    effort: LlmEffort | None = None
    # Набор инструментов — часть «версии промпта» (§7.2): входит в prompt_hash.
    tools: list[ToolSpec] = Field(default_factory=list)
    # Имя инструмента, который модель ОБЯЗАНА вызвать (`tool_choice: {type: "tool"}`
    # Anthropic). None — прежнее поведение (auto). Нужен структурным решениям,
    # где свободный текст недопустим (гейт P-9, Task 0017.1).
    forced_tool: str | None = None
    # Назначение вызова — чья модель и чей дневной бюджет (ADR-024 §1). В
    # prompt_hash не входит: хэш — версия того, что видела модель, а модель и
    # так пишется отдельной колонкой журнала.
    purpose: LlmPurpose = "guest"

    @model_validator(mode="after")
    def _cache_prefix_starts_system(self) -> LlmRequest:
        prefix = self.system_cache_prefix
        if prefix is not None and (not prefix or not (self.system or "").startswith(prefix)):
            raise ValueError("system_cache_prefix must be a non-empty prefix of system")
        return self


# Причины остановки, при которых ответ неполон (#236): лимит выхода Anthropic
# (`max_tokens`) и OpenAI (`max_output_tokens`), окно контекста Anthropic.
# Обрыв посреди вызова инструмента SDK разбирает в правдоподобный неполный
# объект — по аргументам его не узнать, только по причине остановки.
TRUNCATED_STOP_REASONS: Final = frozenset(
    {"max_tokens", "max_output_tokens", "model_context_window_exceeded"}
)
# Отказ модели: классификатор безопасности Anthropic (`refusal`), фильтр OpenAI
# (`content_filter`). Текст и вызовы такого ответа могут оборваться на середине.
REFUSED_STOP_REASONS: Final = frozenset({"refusal", "content_filter"})


class LlmResponse(BaseModel):
    """Ответ модели + учёт вызова (строка `LlmCallLog` с id `call_id`).

    У `complete_whole` при повторе (#236) учёт — сумма обоих вызовов, а `call_id`
    — строка второго.
    """

    call_id: uuid.UUID
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    latency_ms: int
    prompt_hash: str
    # Доли `input_tokens`, оплаченные по цене кэша (issue #138).
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # Инструменты, которые модель просит вызвать (пусто — обычный текстовый ответ).
    tool_calls: list[ToolCall] = Field(default_factory=list)
    stop_reason: str | None = None

    @property
    def truncated(self) -> bool:
        """Ответ оборван лимитом: текст на полуслове, аргументы инструмента неполны."""
        return self.stop_reason in TRUNCATED_STOP_REASONS

    @property
    def refused(self) -> bool:
        """Модель отказалась отвечать — ответ не годится как ответ."""
        return self.stop_reason in REFUSED_STOP_REASONS


class EmbeddingResponse(BaseModel):
    """Векторы текстов в порядке входа + учёт вызова (строка `LlmCallLog`, ADR-024 §4)."""

    call_id: uuid.UUID
    vectors: list[list[float]]
    model: str
    input_tokens: int
    cost_usd: Decimal
    latency_ms: int


class LlmTextDelta(BaseModel):
    """Очередной кусок текста потока (ADR-024 §5)."""

    type: Literal["text_delta"] = "text_delta"
    text: str


class LlmStreamCompleted(BaseModel):
    """Последнее событие потока: весь ответ и его учёт, уже записанный в журнал."""

    type: Literal["completed"] = "completed"
    response: LlmResponse


LlmStreamEvent = LlmTextDelta | LlmStreamCompleted
