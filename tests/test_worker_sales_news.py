"""Полоса новостей города в воркере (spec 0100 §7, #1524): своя задача, живёт после сбоя прохода,
есть только при включённом `ENABLE_SALES_NEWS`. Сам проход — `tests/test_sales_news_rating.py`."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from structlog.testing import capture_logs

from hospitality import worker
from hospitality.integrations.news_feed import RssNewsFeedAdapter
from hospitality.shared.config import get_settings
from hospitality.shared.ports.news_feed import get_news_feed, news_feed_or_none, set_news_feed


async def _instant_sleep(delay: float) -> None:
    del delay
    await asyncio.get_running_loop().run_in_executor(None, lambda: None)


async def test_lane_repeats_and_survives_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    enough = asyncio.Event()
    passes = 0

    async def broken() -> None:
        nonlocal passes
        passes += 1
        if passes == 3:
            enough.set()
        raise RuntimeError("db is down")

    monkeypatch.setattr("hospitality.worker.run_news_pass", broken)
    monkeypatch.setattr("hospitality.worker.asyncio.sleep", _instant_sleep)
    with capture_logs() as logs:
        lane = asyncio.create_task(worker.run_sales_news_lane())
        await asyncio.wait_for(enough.wait(), timeout=10)
        lane.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await lane
    failures = [entry for entry in logs if entry["event"] == "sales.news_pass_failed"]
    assert len(failures) >= 2
    assert {entry["error_code"] for entry in failures} == {"ERR-SALES-101"}


@pytest.mark.parametrize("enabled", ["true", "false"])
async def test_worker_starts_the_lane_only_when_switched_on(
    monkeypatch: pytest.MonkeyPatch, enabled: str
) -> None:
    started = asyncio.Event()

    async def lane() -> None:
        started.set()
        await asyncio.Event().wait()

    async def cycle(*args: object) -> None:
        # Полосы успевают начаться раньше, чем цикл закончится.
        for _ in range(5):
            await asyncio.sleep(0)

    previous = news_feed_or_none()
    monkeypatch.setattr("hospitality.worker.run_sales_news_lane", lane)
    monkeypatch.setattr("hospitality.worker._run_cycle", cycle)
    monkeypatch.setenv("ENABLE_SALES_NEWS", enabled)
    monkeypatch.setenv("NEWS_FEED_BACKEND", "rss")
    get_settings.cache_clear()
    try:
        await worker.run_worker()
        assert started.is_set() is (enabled == "true")
        # Адаптер порта кладёт composition root воркера — по `NEWS_FEED_BACKEND`.
        assert isinstance(get_news_feed(), RssNewsFeedAdapter)
    finally:
        get_settings.cache_clear()
        if previous is not None:
            set_news_feed(previous)
