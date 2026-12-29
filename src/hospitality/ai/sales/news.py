"""Оценка новости города для отдела продаж (spec 0100 §7, ADR-030, п. 6; #1524).

Один вызов `complete_whole(purpose="sales")` с промптом `sales_news_v1` и принудительным
инструментом `rate_news_item`: полезно ли продажам, какому отделу, почему и что можно сделать.
Модели уходят заголовок и аннотация публичной новости, без ссылки и источника; данных отеля,
клиентов и сотрудников в запросе нет. По одной новости на вызов: указание, спрятанное в одной,
не влияет на оценку соседних. Текст новости — недоверенный ввод: модель ничего не исполняет, а
ответ со ссылкой или контактом не принимается (`ai/tools/rate_news_item.py`).

Запрос один на воркер (`news_pass.py`) и на evals (`ai/evals/sales_news.py`).
"""

from __future__ import annotations

from typing import Final

from hospitality.ai.gateway import api as gateway
from hospitality.ai.prompts import load_prompt
from hospitality.ai.tools import rate_news_item
from hospitality.modules.sales import api as sales_api

PROMPT_NAME: Final = "sales_news_v1"
# Две короткие фразы и вердикт — до ≈ 250 токенов по-русски.
MAX_TOKENS: Final = 600


def build_request(news: sales_api.NewsToRate) -> gateway.LlmRequest:
    """Запрос оценки. Угловые скобки новости заменены: её текст не закроет `<news>` сам."""
    lines = [f"Заголовок: {_plain(news.title)}"]
    if news.summary:
        lines.append(f"Аннотация: {_plain(news.summary)}")
    system = load_prompt(PROMPT_NAME)
    return gateway.LlmRequest(
        system=system,
        # Проход оценивает новости подряд: инструкция и инструмент читаются из кэша.
        system_cache_prefix=system,
        messages=[
            gateway.LlmMessage(role="user", content="<news>\n" + "\n".join(lines) + "\n</news>")
        ],
        tools=[rate_news_item.SPEC],
        forced_tool=rate_news_item.NAME,
        max_tokens=MAX_TOKENS,
        purpose="sales",
    )


async def rate_news(
    news: sales_api.NewsToRate, *, provider: gateway.LlmProvider | None = None
) -> sales_api.NewsRating | None:
    """Оценка новости; ответ не по форме — `None`. Внутри `tenant_context` (бюджет отеля, P-4);
    ошибки шлюза уходят вызывающему."""
    return rating_of(await gateway.complete_whole(build_request(news), provider=provider))


def rating_of(response: gateway.LlmResponse) -> sales_api.NewsRating | None:
    call = next((c for c in response.tool_calls if c.name == rate_news_item.NAME), None)
    return rate_news_item.parse(call.arguments) if call is not None else None


def _plain(text: str) -> str:
    return text.replace("<", "‹").replace(">", "›")
