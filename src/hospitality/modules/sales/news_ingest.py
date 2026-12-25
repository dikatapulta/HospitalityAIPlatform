"""Чтение лент новостей города (spec 0100 §7, #1524) — шаг прохода `ai/sales/news_pass.py`.

Ленты — `TenantConfig.sales.news_sources`, каждая спрашивается раз в `news_interval_hours`,
не прочитанная — через час (чаще не даёт и порт, `MIN_FETCH_INTERVAL`). Порт опрашивается вне
транзакции; новости и курсор пишутся одной транзакцией: оборванный проход повторит пачку, а
повтор гасит UNIQUE по ссылке (P-8). Сбой одной ленты не останавливает остальных
(ERR-SALES-100): время первого отказа ложится в `failed_since`, и отдел видит его на вкладке.

Хранение — `NEWS_RETENTION_DAYS` от дня, когда новость увидели; новость, опубликованная раньше
этого срока, не берётся — иначе лента вернула бы удалённое. Удаление — в этом же проходе и в
общем ретеншне (`retention.py`): выключенный раздел новости тоже не копит.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Final
from urllib.parse import urlsplit

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.sales.news_models import SalesNewsFeed, SalesNewsItem
from hospitality.modules.sales.scrub import rowcount
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_news_feed
from hospitality.shared.ports.news_feed import (
    MIN_FETCH_INTERVAL,
    NewsBatch,
    NewsFeedUnavailableError,
    NewsItem,
    UnknownCursorError,
    get_news_feed,
)
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_SALES_NEWS_FEED_FAILED: Final = "ERR-SALES-100"
NEWS_RETENTION_DAYS: Final = 90
# Дата «из будущего» дальше часового разнобоя часов — ошибка ленты: такая новость висела бы
# первой всегда. Она остаётся новостью без даты.
_CLOCK_SLACK: Final = timedelta(hours=1)


def news_enabled() -> bool:
    return get_settings().enable_sales_news


def digest(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()


def host_of(address: str) -> str:
    return urlsplit(address).hostname or address


async def list_news_hotels() -> list[tuple[uuid.UUID, TenantConfig]]:
    """Отели, у которых включён раздел и заданы ленты; выключатель выключен — никого."""
    if not news_enabled():
        return []
    hotels: list[tuple[uuid.UUID, TenantConfig]] = []
    async with platform_session_scope() as session:
        tenant_ids = await list_configured_tenant_ids(session)
    for tenant_id in tenant_ids:
        try:
            async with platform_session_scope() as session:
                config = await load_tenant_config(session, tenant_id)
        except AppError as error:
            logger.warning(
                "sales.news_config_unavailable", tenant_id=str(tenant_id), error_code=error.code
            )
            continue
        if config.sales_enabled and config.sales.news_sources:
            hotels.append((tenant_id, config))
    return hotels


async def collect_news(config: TenantConfig) -> int:
    """Прочитать ленты отеля, которым пора; вернуть число новых новостей. Внутри
    `tenant_context` (P-4)."""
    rules = config.sales
    now = utc_now()
    await delete_old_news(now)
    async with session_scope() as session:
        # Ленту убрали из настроек — её курсор не нужен; новости доживают свой срок.
        await session.execute(
            delete(SalesNewsFeed).where(SalesNewsFeed.source.not_in(rules.news_sources))
        )
        states = {row.source: row for row in await session.scalars(select(SalesNewsFeed))}
    stored = 0
    for source in rules.news_sources:
        state = states.get(source)
        if state is not None:
            interval = timedelta(hours=rules.news_interval_hours)
            pause = MIN_FETCH_INTERVAL if state.failed_since is not None else interval
            if now < state.checked_at + pause:
                continue
        stored += await _read_feed(source, state.cursor if state is not None else None)
    return stored


async def _read_feed(source: str, cursor: str | None) -> int:
    try:
        batch = await _fetch(source, cursor)
        stored = await _store(source, batch)
    except NewsFeedUnavailableError as error:
        # Сайт не ответил или адрес негодный: чинит отдел, трассировка ничего не добавит.
        logger.warning(
            "sales.news_feed_failed",
            error_code=ERR_SALES_NEWS_FEED_FAILED,
            host=host_of(source),
            kind=type(error).__name__,
        )
        await _mark_failed(source)
        return 0
    except Exception:
        logger.error(
            "sales.news_feed_failed",
            error_code=ERR_SALES_NEWS_FEED_FAILED,
            host=host_of(source),
            exc_info=True,
        )
        await _mark_failed(source)
        return 0
    record_sales_news_feed("read")
    logger.info(
        "sales.news_feed_read", host=host_of(source), fetched=len(batch.items), stored=stored
    )
    return stored


async def _fetch(source: str, cursor: str | None) -> NewsBatch:
    try:
        return await get_news_feed().fetch_items(source, cursor=cursor)
    except UnknownCursorError:
        if cursor is None:
            raise
    # Сменили адаптер или перезапустили Fake: лента читается с начала, повторы — мимо по ссылке.
    logger.warning("sales.news_cursor_reset", host=host_of(source))
    return await get_news_feed().fetch_items(source, cursor=None)


def _row(item: NewsItem, tenant_id: uuid.UUID, now: datetime) -> dict[str, object]:
    published = item.published_at
    if published is not None and published > now + _CLOCK_SLACK:
        published = None
    return {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "source": item.source,
        "link": item.link,
        "link_digest": digest(item.link),
        "title": item.title,
        "summary": item.summary,
        "published_at": published,
        "created_at": now,
    }


async def _store(source: str, batch: NewsBatch) -> int:
    now = utc_now()
    tenant_id = current_tenant_id()
    oldest = now - timedelta(days=NEWS_RETENTION_DAYS)
    rows = [
        _row(item, tenant_id, now)
        for item in batch.items
        if item.published_at is None or item.published_at >= oldest
    ]
    async with session_scope() as session:
        stored = 0
        if rows:
            fresh = await session.scalars(
                insert(SalesNewsItem)
                .values(rows)
                .on_conflict_do_nothing(constraint="uq_sales_news_items_link")
                .returning(SalesNewsItem.id)
            )
            stored = len(fresh.all())
        read = {"cursor": batch.cursor, "checked_at": now, "failed_since": None}
        await session.execute(
            insert(SalesNewsFeed)
            .values(tenant_id=tenant_id, source_digest=digest(source), source=source, **read)
            .on_conflict_do_update(index_elements=["tenant_id", "source_digest"], set_=read)
        )
    return stored


async def _mark_failed(source: str) -> None:
    """Попытка не удалась: курсор прежний, время первого отказа — до удачного чтения."""
    record_sales_news_feed("failed")
    now = utc_now()
    statement = insert(SalesNewsFeed).values(
        tenant_id=current_tenant_id(),
        source_digest=digest(source),
        source=source,
        checked_at=now,
        failed_since=now,
    )
    async with session_scope() as session:
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["tenant_id", "source_digest"],
                set_={
                    "checked_at": now,
                    "failed_since": func.coalesce(SalesNewsFeed.failed_since, now),
                },
            )
        )


async def delete_old_news(now: datetime) -> int:
    """Новости старше срока — удалить; созданный из новости запрос остаётся."""
    async with session_scope() as session:
        return await rowcount(
            session,
            delete(SalesNewsItem).where(
                SalesNewsItem.created_at < now - timedelta(days=NEWS_RETENTION_DAYS)
            ),
        )
