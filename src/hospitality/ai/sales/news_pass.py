"""Проход новостей города (spec 0100 §7, #1524) — своя полоса воркера (`worker.py`).

Раз в `worker_sales_news_interval_seconds`: у каждого отеля с включёнными «Продажами» и лентами —
прочитать ленты, которым пора (`sales_api.collect_news`), затем отдать модели новости, ждущие
оценки, по одной. Останавливают оценку дневной предел отеля `news_daily_items` и дневной бюджет
назначения `sales`: дальше новости показываются без оценки. Модели нет (`LLM_MODEL_SALES`
пуст) — ленты читаются, оценки нет. Модель не ответила вовремя — новость и оценка этого отеля
ждут следующего прохода. Модель отказала (ERR-AI-003) или ответила не по форме — новость остаётся
без оценки: одна такая не держит очередь, и второй раз за неё не платим.
Сбой одного отеля не останавливает остальных (P-4).
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog

from hospitality.ai.gateway import api as gateway
from hospitality.ai.sales.news import rate_news
from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_news_rating
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_SALES_NEWS_PASS_FAILED: Final = "ERR-SALES-101"  # noqa: S105 — код ошибки


async def run_news_pass(*, provider: gateway.LlmProvider | None = None) -> None:
    """Один проход по отелям. `provider` подменяют тесты, боевой — модель назначения `sales`."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        for tenant_id, config in await sales_api.list_news_hotels():
            with (
                tenant_context(tenant_id),
                structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)),
            ):
                try:
                    await sales_api.collect_news(config)
                    await rate_waiting_news(config, provider=provider)
                except Exception:
                    logger.error(
                        "sales.news_pass_failed",
                        error_code=ERR_SALES_NEWS_PASS_FAILED,
                        exc_info=True,
                    )


async def rate_waiting_news(
    config: TenantConfig, *, provider: gateway.LlmProvider | None = None
) -> int:
    """Оценить ждущие новости отеля до предела дня; вернуть, сколько оценено."""
    if not get_settings().llm_model_sales:
        return 0
    rated = 0
    while (news := await sales_api.claim_news_to_rate(config)) is not None:
        try:
            rating = await rate_news(news, provider=provider)
        except AppError as error:
            if error.code == gateway.ERR_AI_INCOMPLETE_ANSWER:
                rating = None
            else:
                await _stop(config, news.id, error)
                break
        if rating is None:
            record_sales_news_rating("unusable")
            logger.warning(
                "sales.news_rating_unusable",
                error_code=ERR_SALES_NEWS_PASS_FAILED,
                news_id=str(news.id),
            )
            continue
        await sales_api.save_news_rating(news.id, rating)
        record_sales_news_rating("useful" if rating.useful else "not_useful")
        rated += 1
    if rated:
        logger.info("sales.news_rated", items=rated)
    return rated


async def _stop(config: TenantConfig, news_id: uuid.UUID, error: AppError) -> None:
    """Бюджет дня исчерпан или модель не ответила: проход отеля кончен."""
    if error.code != gateway.ERR_AI_PROVIDER_ERROR:
        await sales_api.release_news_claim(news_id)
    if error.code == gateway.ERR_AI_BUDGET_EXCEEDED:
        record_sales_news_rating("budget")
        await sales_api.defer_news_rating(config, reason="budget")
        return
    record_sales_news_rating("failed")
    logger.warning(
        "sales.news_rating_failed",
        error_code=ERR_SALES_NEWS_PASS_FAILED,
        gateway_code=error.code,
        news_id=str(news_id),
    )
