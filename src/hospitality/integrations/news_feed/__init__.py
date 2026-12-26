"""Адаптеры порта лент новостей города (spec 0100 §7, ADR-030) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.news_feed.fake import FakeNewsFeedAdapter
from hospitality.integrations.news_feed.rss import RssNewsFeedAdapter
from hospitality.integrations.news_feed.samples import sample_news
from hospitality.shared.config import Settings
from hospitality.shared.db import utc_now
from hospitality.shared.ports.news_feed import NewsFeedPort

__all__ = ["FakeNewsFeedAdapter", "RssNewsFeedAdapter", "build_news_feed"]


def build_news_feed(settings: Settings) -> NewsFeedPort:
    """Адаптер по `NEWS_FEED_BACKEND` — зовёт только composition root. Fake приложения
    показывает выдуманные новости: на staging и в dev вкладка не пустая."""
    if settings.news_feed_backend == "rss":
        return RssNewsFeedAdapter()
    return FakeNewsFeedAdapter(samples=lambda source: sample_news(source, utc_now()))
