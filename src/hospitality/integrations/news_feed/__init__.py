"""Адаптеры порта лент новостей города (spec 0100 §7, ADR-030) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.news_feed.fake import FakeNewsFeedAdapter
from hospitality.integrations.news_feed.rss import RssNewsFeedAdapter
from hospitality.shared.config import Settings
from hospitality.shared.ports.news_feed import NewsFeedPort

__all__ = ["FakeNewsFeedAdapter", "RssNewsFeedAdapter", "build_news_feed"]


def build_news_feed(settings: Settings) -> NewsFeedPort:
    """Адаптер по `NEWS_FEED_BACKEND` — зовёт только composition root."""
    if settings.news_feed_backend == "rss":
        return RssNewsFeedAdapter()
    return FakeNewsFeedAdapter()
