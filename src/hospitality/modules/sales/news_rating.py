"""Очередь новостей на оценку модели (spec 0100 §7, #1524). Модель зовёт `ai/sales/news_pass.py`:
модуль слой `ai/` не видит (R-5), отсюда он получает новость и сюда кладёт ответ.

Новость отдаётся модели один раз: `rating_started_at` ставится до вызова, поэтому ни сбой
процесса, ни второй воркер при выкладке за неё дважды не платят. Не ответил провайдер — отметка
снимается (`release_news_claim`), новость ждёт следующего прохода. Первыми идут свежие; новость,
которую увидели раньше `RATE_WINDOW`, не оценивается: дневной предел не тратится на старое.
Предел `news_daily_items` считается днём отеля (§9).
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from typing import Final

from sqlalchemy import ColumnElement, func, or_, select, update

from hospitality.modules.sales.news_models import SalesNewsItem
from hospitality.modules.sales.news_schemas import NewsRating, NewsToRate
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

RATE_WINDOW: Final = timedelta(days=2)


def shown_at() -> ColumnElement[datetime]:
    """Когда случилась новость для порядка списка: публикация, без неё — когда увидели."""
    return func.coalesce(SalesNewsItem.published_at, SalesNewsItem.created_at)


def day_start(config: TenantConfig, now: datetime) -> datetime:
    """Полночь отеля: от неё считается дневной предел оценок."""
    today = now.astimezone(config.tzinfo).date()
    return datetime.combine(today, time.min, tzinfo=config.tzinfo)


def waits_for_rating(now: datetime) -> ColumnElement[bool]:
    return (
        SalesNewsItem.rating_started_at.is_(None)
        & SalesNewsItem.hidden_at.is_(None)
        & (SalesNewsItem.created_at >= now - RATE_WINDOW)
    )


async def claim_news_to_rate(config: TenantConfig) -> NewsToRate | None:
    """Следующая новость для модели; None — оценивать нечего или предел дня исчерпан (тогда
    ждущие помечены: вкладка скажет, что оценка на сегодня исчерпана)."""
    now = utc_now()
    async with session_scope() as session:
        used = await session.scalar(
            select(func.count()).where(SalesNewsItem.rating_started_at >= day_start(config, now))
        )
        if (used or 0) < config.sales.news_daily_items:
            row = await session.scalar(
                select(SalesNewsItem)
                .where(waits_for_rating(now))
                .order_by(shown_at().desc(), SalesNewsItem.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            row.rating_started_at = now
            return NewsToRate(id=row.id, title=row.title, summary=row.summary)
    await defer_news_rating(config, reason="daily_items")
    return None


async def release_news_claim(news_id: uuid.UUID) -> None:
    """Провайдер не ответил: оценки не было, новость ждёт следующего прохода."""
    async with session_scope() as session:
        await session.execute(
            update(SalesNewsItem)
            .where(SalesNewsItem.id == news_id, SalesNewsItem.rated_at.is_(None))
            .values(rating_started_at=None)
        )


async def save_news_rating(news_id: uuid.UUID, rating: NewsRating) -> None:
    """Записать оценку. У новости «не для продаж» отдела и совета нет."""
    async with session_scope() as session:
        await session.execute(
            update(SalesNewsItem)
            .where(SalesNewsItem.id == news_id)
            .values(
                rated_at=utc_now(),
                useful=rating.useful,
                department=rating.department if rating.useful else None,
                why=rating.why,
                action=rating.action if rating.useful else None,
            )
        )


async def defer_news_rating(config: TenantConfig, *, reason: str) -> None:
    """На сегодня оценка исчерпана — предел новостей или бюджет назначения: пометить ждущих."""
    now = utc_now()
    today = day_start(config, now)
    async with session_scope() as session:
        deferred = await session.scalars(
            update(SalesNewsItem)
            .where(
                waits_for_rating(now),
                or_(
                    SalesNewsItem.rating_deferred_at.is_(None),
                    SalesNewsItem.rating_deferred_at < today,
                ),
            )
            .values(rating_deferred_at=now)
            .returning(SalesNewsItem.id)
        )
        count = len(deferred.all())
    if count:
        logger.info("sales.news_rating_deferred", reason=reason, items=count)
