"""Цена по длине запроса (Haiku 5.5, spec 0094 §5): стоимость вызова и резерв.

Страница цен Anthropic, сверено 09.12.2026: запрос до 100 000 токенов входа — $0,10 /
$0,50, кэш $0,125 / $0,01; длиннее — весь запрос по $0,50 / $2,50, кэш $0,625 / $0,05.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from hospitality.ai.gateway import service
from hospitality.ai.gateway.price_list import (
    LONG_PROMPT_PRICING,
    MODEL_CACHE_PRICING_USD_PER_MTOK,
    MODEL_PRICING_USD_PER_MTOK,
    long_prompt_pricing,
)
from hospitality.ai.gateway.provider import LlmProviderResult

HAIKU = "claude-haiku-5-5"


def _cost(
    input_tokens: int, output_tokens: int, *, cache_write: int = 0, cache_read: int = 0
) -> Decimal:
    return service._compute_cost(
        LlmProviderResult(
            text="",
            model=HAIKU,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=cache_write,
            cache_read_input_tokens=cache_read,
        )
    )


@pytest.mark.parametrize(
    ("input_tokens", "output_tokens", "cache_write", "cache_read", "expected"),
    [
        # Вопрос помощника (§5): 8 тыс. префикса из кэша, 1,5 тыс. нового, 300 выхода.
        (9_500, 300, 0, 8_000, Decimal("0.00038")),
        # Ровно порог — ещё короткая строка.
        (100_000, 1_000, 0, 0, Decimal("0.0105")),
        # На токен длиннее — весь запрос, выход тоже, по длинной.
        (100_001, 1_000, 0, 0, Decimal("0.0525005")),
        # Длинный запрос с кэшем: доли кэша — по длинной строке кэша.
        (150_000, 300, 10_000, 120_000, Decimal("0.023")),
    ],
)
def test_haiku_5_5_cost_follows_prompt_length(
    input_tokens: int, output_tokens: int, cache_write: int, cache_read: int, expected: Decimal
) -> None:
    cost = _cost(input_tokens, output_tokens, cache_write=cache_write, cache_read=cache_read)
    assert cost == expected


def test_models_without_tiers_keep_one_price() -> None:
    assert long_prompt_pricing("claude-sonnet-5", 900_000) is None


@pytest.mark.parametrize("model", sorted(LONG_PROMPT_PRICING))
def test_long_prompt_rows_are_dearer_than_base(model: str) -> None:
    """Длинная строка дороже короткой по всем четырём ценам и сохраняет их порядок."""
    tier = LONG_PROMPT_PRICING[model]
    base = (*MODEL_PRICING_USD_PER_MTOK[model], *MODEL_CACHE_PRICING_USD_PER_MTOK[model])
    long = (*tier.price, *tier.cache_price)

    assert all(dear > cheap for dear, cheap in zip(long, base, strict=True))
    write_price, read_price = tier.cache_price
    assert read_price < tier.price[0] < write_price


def test_reserve_takes_long_price_when_estimate_crosses_threshold() -> None:
    """Резерв не занижен: оценка входа выше порога — цена длинного запроса."""
    assert service._reserve_pricing(HAIKU, Decimal(100_000)) == MODEL_PRICING_USD_PER_MTOK[HAIKU]
    assert service._reserve_pricing(HAIKU, Decimal(100_001)) == LONG_PROMPT_PRICING[HAIKU].price
