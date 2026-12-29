"""Страница входа при занятых местах argon2 (#1765): отказ своим текстом, без траты бюджета."""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient

from hospitality.shared import hash_slots
from hospitality.shared.config import get_settings
from hospitality.shared.hash_slots import HashKind, hash_slot
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from tests.conftest import FakeRateLimitRedis

BUSY_TEXT = "Сейчас много входов одновременно. Подождите минуту и попробуйте ещё раз."


async def test_busy_argon2_shows_try_again_and_spends_nothing(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    monkeypatch.setattr(hash_slots, "WAIT_SECONDS", 0.05)
    release = asyncio.Event()

    async def occupy() -> None:
        async with hash_slot(HashKind.ARGON2):
            await release.wait()

    holders = [asyncio.create_task(occupy()) for _ in range(hash_slots.ARGON2_CONCURRENCY)]
    await asyncio.sleep(0)
    try:
        response = await submit_login(client, portal_hotel.login)
    finally:
        release.set()
        await asyncio.gather(*holders)
        get_settings.cache_clear()
    assert response.status_code == 429
    assert BUSY_TEXT in response.text
    assert fake_redis.counters == {}
    # Место освободилось — тот же вход проходит.
    assert (await submit_login(client, portal_hotel.login)).status_code == 303
