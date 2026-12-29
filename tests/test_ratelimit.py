"""Канонический Redis-счётчик rate-limit (issue #41, spec 0023, план тестов п.1).

Живой Redis не нужен: счётчик проверяется на `FakeRateLimitRedis` (протокол
`RateLimitRedis`) — юнит-тесты CI идут без сервиса Redis. Поведение на живом
Redis покрывает smoke-набор (compose поднимает redis:7).
"""

from __future__ import annotations

import itertools
import time
import uuid

import pytest
from structlog.testing import capture_logs

from hospitality.platform.staff_credentials import (
    ERR_AUTH_LOGIN_RATE_LIMITED,
    reserve_login_attempt,
)
from hospitality.shared import ratelimit
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.ratelimit import consume_rate_limit, peek_rate_limit, refund_rate_limit
from tests.conftest import FakeRateLimitRedis

LIMIT = 3
WINDOW = 600


async def test_allows_up_to_limit_then_rejects() -> None:
    """N событий проходят, (N+1)-е отклонено; first_rejection — только у него."""
    client = FakeRateLimitRedis()
    for expected_count in range(1, LIMIT + 1):
        decision = await consume_rate_limit(
            "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
        )
        assert decision.allowed
        assert decision.count == expected_count
        assert decision.available

    rejected = await consume_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert not rejected.allowed
    assert rejected.first_rejection  # момент единственного ответа-отказа

    rejected_again = await consume_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert not rejected_again.allowed
    assert not rejected_again.first_rejection  # дальше — молча


async def test_window_rollover_resets_count() -> None:
    """Смена окна (bucket в ключе) сама обнуляет счёт — EXPIRE лишь гигиена."""
    client = FakeRateLimitRedis()
    for _ in range(LIMIT + 1):
        await consume_rate_limit(
            "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
        )

    next_window = await consume_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=WINDOW
    )
    assert next_window.allowed
    assert next_window.count == 1


async def test_scopes_and_keys_are_isolated() -> None:
    """Разные scope и разные key считаются независимо (изоляция тенантов — P-4)."""
    client = FakeRateLimitRedis()
    for _ in range(LIMIT + 1):
        await consume_rate_limit(
            "scope_a", "tenant-a:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
        )

    other_scope = await consume_rate_limit(
        "scope_b", "tenant-a:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    other_key = await consume_rate_limit(
        "scope_a", "tenant-b:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert other_scope.allowed
    assert other_key.allowed


async def test_unavailable_redis_fails_open() -> None:
    """Redis упал → allowed=True, available=False (spec 0023: отказ хуже перерасхода)."""
    client = FakeRateLimitRedis()
    client.fail = True
    decision = await consume_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert decision.allowed
    assert not decision.available
    assert not decision.first_rejection  # fail-open не порождает ответ-отказ


async def test_peek_does_not_spend_budget() -> None:
    """Issue #207: проверка бюджета не тратит его — иначе успешный вход в
    кабинет съедал бы попытки, отведённые на подбор пароля."""
    client = FakeRateLimitRedis()
    for _ in range(LIMIT * 2):
        decision = await peek_rate_limit(
            "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
        )
        assert decision.allowed
        assert decision.count == 0

    assert client.counters == {}  # ни одного INCR


async def test_peek_sees_events_of_consume_and_closes_at_limit() -> None:
    """Пара к consume: тот же ключ и то же окно — счёт общий."""
    client = FakeRateLimitRedis()
    for _ in range(LIMIT):
        await consume_rate_limit(
            "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
        )

    exhausted = await peek_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert not exhausted.allowed
    assert exhausted.count == LIMIT

    next_window = await peek_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=WINDOW
    )
    assert next_window.allowed  # смена окна обнуляет счёт и для peek


async def test_peek_fails_open_when_redis_is_down() -> None:
    client = FakeRateLimitRedis()
    client.fail = True
    decision = await peek_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert decision.allowed
    assert not decision.available


async def test_expire_is_set_on_key_creation() -> None:
    """TTL ставится при создании ключа (гигиена: ключи прошлых окон умирают сами)."""
    client = FakeRateLimitRedis()
    await consume_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    (redis_key,) = client.counters
    assert redis_key == f"ratelimit:test_scope:{WINDOW}:tenant:chat:0"
    assert client.ttls[redis_key] == WINDOW * 2


async def test_refund_returns_the_reserved_event() -> None:
    """Возврат резерва (#1133) попадает в окно резерва и снимает его с счёта."""
    client = FakeRateLimitRedis()
    for _ in range(LIMIT):
        await consume_rate_limit(
            "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
        )
    await refund_rate_limit(
        "test_scope", "tenant:chat", window_seconds=WINDOW, now=0, client=client
    )
    after = await peek_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client, now=0
    )
    assert after.allowed
    assert after.count == LIMIT - 1


async def test_refund_fails_open_when_redis_is_down() -> None:
    """Redis упал на возврате — WARNING и ничего: вход с доказанным паролем не падает,
    резерв остаётся списанием (ревью PR #1137)."""
    client = FakeRateLimitRedis()
    client.fail = True
    with capture_logs() as logs:
        await refund_rate_limit(
            "test_scope", "tenant:chat", window_seconds=WINDOW, now=0, client=client
        )
    assert [entry["event"] for entry in logs] == ["rate_limit_backend_unavailable"]
    assert logs[0]["log_level"] == "warning"


async def test_refund_of_lost_key_gets_expiry() -> None:
    """Ключ пропал между резервом и возвратом (рестарт Redis): INCRBY -1 создаёт его со
    счётом −1 — без срока он жил бы вечно (ревью PR #1137)."""
    client = FakeRateLimitRedis()
    await refund_rate_limit(
        "test_scope", "tenant:chat", window_seconds=WINDOW, now=0, client=client
    )
    (redis_key,) = client.counters
    assert client.counters[redis_key] == -1
    assert client.ttls[redis_key] == WINDOW * 2


async def test_amount_counts_volume_and_peek_sees_it() -> None:
    """`amount` — вес события (деньги чата, spec 0023 §5): счёт растёт на вес,
    EXPIRE ставится на первом взносе, peek видит набранный объём."""
    client = FakeRateLimitRedis()
    first = await consume_rate_limit(
        "spend", "tenant:chat", limit=1000, window_seconds=WINDOW, amount=700, client=client, now=0
    )
    assert first.count == 700
    assert first.allowed
    assert list(client.ttls.values()) == [WINDOW * 2]

    await consume_rate_limit(
        "spend", "tenant:chat", limit=1000, window_seconds=WINDOW, amount=400, client=client, now=0
    )
    peeked = await peek_rate_limit(
        "spend", "tenant:chat", limit=1000, window_seconds=WINDOW, client=client, now=0
    )
    assert peeked.count == 1100
    assert not peeked.allowed


async def test_wall_clock_crossing_window_mid_test_keeps_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регресс #331: настенные часы перешагивают границу окна на каждом вызове,
    а счёт копится — часы лимита на тест остановила `_frozen_ratelimit_clock`.
    Без неё каждый вызов попал бы в новое окно, и лимит не сработал бы никогда."""
    real_time = time.time
    ticks = itertools.count()
    monkeypatch.setattr(time, "time", lambda: real_time() + next(ticks) * WINDOW)
    client = FakeRateLimitRedis()
    for _ in range(LIMIT):
        await consume_rate_limit(
            "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client
        )
    rejected = await consume_rate_limit(
        "test_scope", "tenant:chat", limit=LIMIT, window_seconds=WINDOW, client=client
    )
    assert not rejected.allowed
    assert rejected.count == LIMIT + 1


async def test_login_budget_keeps_count_when_wall_clock_crosses_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регресс #1762: бюджет входа берёт часы сам и передаёт их `now=` — фикстура
    останавливает и их, иначе граница окна между попытками обнуляла счёт."""
    settings = get_settings()
    real_time, ticks = time.time, itertools.count()
    window = settings.staff_login_rate_limit_window_seconds
    monkeypatch.setattr(time, "time", lambda: real_time() + next(ticks) * window)
    client = FakeRateLimitRedis()
    monkeypatch.setattr(ratelimit, "create_redis_client", lambda: client)
    tenant_id = uuid.uuid4()
    for _ in range(settings.staff_login_rate_limit_attempts):
        await reserve_login_attempt(tenant_id, "0001", "203.0.113.9")
    with pytest.raises(AppError) as refused:
        await reserve_login_attempt(tenant_id, "0001", "203.0.113.9")
    assert refused.value.code == ERR_AUTH_LOGIN_RATE_LIMITED
