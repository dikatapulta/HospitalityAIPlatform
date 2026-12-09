"""Прайс-лист шлюза — реестр моделей: кто обслуживает модель и почём (§7.2).

Единственное место истины для стоимости вызова и для того, с какой моделью
процесс вправе стартовать (`validate_configured_model`, issue #137). Строки
сгруппированы по провайдеру: `LLM_MODEL` выбирает модель, а с ней и адаптер —
отдельной настройки провайдера нет, и разойтись им не с чем (ADR-020).

Отдельным файлом, а не в `service.py`: таблицу читают и учёт стоимости
(`service.py`), и сборка провайдера (`providers.py`), а `service.py` и без неё
за границей R-3.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

ProviderName = Literal["anthropic", "openai"]

# $/1M токенов (input, output). Модель вне таблицы — ошибка конфигурации, и
# процесс с ней не поднимается: стоимость каждого вызова обязана считаться.
# Меняешь строку — сверяй со страницей цен её провайдера и обновляй дату.
_PRICE_LIST: Final[dict[ProviderName, dict[str, tuple[Decimal, Decimal]]]] = {
    # https://platform.claude.com/docs/en/about-claude/pricing, сверено 05.10.2026,
    # Haiku 5.5 — 09.12.2026. Кандидаты рантайма гостевого диалога (Task 0015) —
    # Haiku 4.5 и Sonnet 5; модель гостя — Sonnet 5 (ADR-012). Sonnet 5 стоит $2/$10:
    # интро-цена стала постоянной, повышение до $3/$15 с 01.09.2026 отменено (issue
    # #348; до него здесь стояло $3/$15: расход завышен в 1,5 раза, потолок $10
    # срабатывал на ≈$6,67 по счёту). Haiku 5.5 — помощник кабинета (spec 0094 §5);
    # здесь его цена запроса до 100 тыс. токенов, длиннее — `LONG_PROMPT_PRICING`.
    "anthropic": {
        "claude-opus-4-8": (Decimal("5.00"), Decimal("25.00")),
        "claude-sonnet-5": (Decimal("2.00"), Decimal("10.00")),
        "claude-haiku-4-5": (Decimal("1.00"), Decimal("5.00")),
        "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
    },
    # https://developers.openai.com/api/docs/pricing, сверено 05.10.2026 (ADR-020).
    # Кандидаты bake-off'а против Sonnet 5; гостей не обслуживают до #373.
    # Цены — для запросов до 272K токенов входа: длиннее у OpenAI вход и кэш
    # вдвое дороже, выход — в 1,5 раза, но ход гостя на два порядка короче.
    # Модель группы обязана поддерживать `reasoning.effort: "none"` и
    # `prompt_cache_options` (только GPT-5.6+) — адаптер шлёт оба всегда (ADR-020 §4, §5).
    "openai": {
        "gpt-6-luna": (Decimal("0.10"), Decimal("0.50")),
        "gpt-5.6-luna": (Decimal("0.20"), Decimal("1.20")),
    },
}

MODEL_PRICING_USD_PER_MTOK: Final[dict[str, tuple[Decimal, Decimal]]] = {
    model: price for models in _PRICE_LIST.values() for model, price in models.items()
}

# Кэш промпта (issue #138): $/1M токенов (запись в кэш на 5 минут, чтение из кэша).
# Строка — у каждой модели провайдера, чей адаптер ставит точку кэша (Anthropic);
# у OpenAI кэш выключен (ADR-020 §5), и токенов кэша его адаптер в порт не отдаёт.
# Та же страница цен Anthropic, сверено 11.11.2026 (Haiku 5.5 — 09.12.2026): запись —
# 1,25× входа, чтение — 0,1× у всех четырёх моделей; у новых моделей чтение бывает
# 0,05× — поэтому ценой, а не множителем.
MODEL_CACHE_PRICING_USD_PER_MTOK: Final[dict[str, tuple[Decimal, Decimal]]] = {
    "claude-opus-4-8": (Decimal("6.25"), Decimal("0.50")),
    "claude-sonnet-5": (Decimal("2.50"), Decimal("0.20")),
    "claude-haiku-4-5": (Decimal("1.25"), Decimal("0.10")),
    "claude-haiku-5-5": (Decimal("0.125"), Decimal("0.01")),
}


@dataclass(frozen=True)
class LongPromptPricing:
    """Цены запроса, чей вход длиннее порога: все четыре, $/1M токенов.

    Вход считается целиком, с долями кэша (`LlmProviderResult.input_tokens`): так
    его меряет провайдер, и запрос выше порога платит дороже весь — и выход, и
    прочитанное из кэша.
    """

    threshold_tokens: int
    price: tuple[Decimal, Decimal]  # вход, выход
    cache_price: tuple[Decimal, Decimal]  # запись в кэш на 5 минут, чтение


# Модели с ценой по длине запроса. Та же страница цен Anthropic, раздел «Long context
# pricing», сверено 09.12.2026: у Haiku 5.5 запрос больше 100 000 токенов входа стоит
# впятеро дороже. Без этой строки такой вызов записался бы в журнал впятеро дешевле
# счёта, и дневной потолок назначения пропускал бы лишнее.
LONG_PROMPT_PRICING: Final[dict[str, LongPromptPricing]] = {
    "claude-haiku-5-5": LongPromptPricing(
        threshold_tokens=100_000,
        price=(Decimal("0.50"), Decimal("2.50")),
        cache_price=(Decimal("0.625"), Decimal("0.05")),
    ),
}


def long_prompt_pricing(model: str, prompt_tokens: int | Decimal) -> LongPromptPricing | None:
    """Цены длинного запроса, если у модели они есть и вход длиннее порога; иначе None."""
    tier = LONG_PROMPT_PRICING.get(model)
    if tier is None or prompt_tokens <= tier.threshold_tokens:
        return None
    return tier


MODEL_PROVIDER: Final[dict[str, ProviderName]] = {
    model: provider for provider, models in _PRICE_LIST.items() for model in models
}

# Модели эмбеддингов — отдельной группой (ADR-024 §3): $/1M токенов входа, выхода
# у них нет. Отдельно, чтобы `LLM_MODEL` не принял модель эмбеддингов за модель
# чата, а `LLM_EMBEDDING_MODEL` — наоборот.
_EMBEDDING_PRICE_LIST: Final[dict[ProviderName, dict[str, Decimal]]] = {
    # https://developers.openai.com/api/docs/pricing, сверено 28.10.2026 (ADR-024).
    "openai": {
        "text-embedding-3-small": Decimal("0.02"),
    },
}

EMBEDDING_PRICING_USD_PER_MTOK: Final[dict[str, Decimal]] = {
    model: price for models in _EMBEDDING_PRICE_LIST.values() for model, price in models.items()
}
EMBEDDING_MODEL_PROVIDER: Final[dict[str, ProviderName]] = {
    model: provider for provider, models in _EMBEDDING_PRICE_LIST.items() for model in models
}

# Провайдеры, чей адаптер умеет поток (`LlmStreamingProvider`, ADR-024 §5). У
# Anthropic потока нет: его никто не зовёт (NG-8), появится вместе с назначением
# на модели Claude.
STREAMING_PROVIDERS: Final[frozenset[ProviderName]] = frozenset({"openai"})

# Провайдеры, чей адаптер передаёт картинки (`LlmMessage.images`, spec 0049 Р-13).
# У OpenAI их нет: фото гостя не уходит провайдеру, не вписанному в политику
# для файлов (ADR-020 §8), и второй формат блоков без потребителя не нужен (NG-8).
IMAGE_PROVIDERS: Final[frozenset[ProviderName]] = frozenset({"anthropic"})

# Размерность вектора — часть схемы (`vector(1536)`, spec 0048 §4): вектор другой
# длины шлюз не отдаёт (ADR-024 §3).
EMBEDDING_DIMENSIONS: Final = 1536
