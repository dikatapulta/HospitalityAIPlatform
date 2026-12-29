"""Места дорогих хэшей (`shared/hash_slots.py`, #1765): не больше двух разом, отказ «занято».

Счётчик — в подменённой функции хэша: она стоит в потоке, как настоящий argon2/bcrypt,
и запоминает, сколько её копий шло одновременно.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from hospitality.shared import hash_slots
from hospitality.shared.hash_slots import (
    ERR_HASH_BUSY,
    HashBusyError,
    HashKind,
    hash_slot,
    run_hash,
)
from hospitality.shared.metrics import hash_busy_total


class ConcurrencyProbe:
    """Функция «хэша» для потока: держит `seconds`, считает пик одновременных копий."""

    def __init__(self, seconds: float = 0.05) -> None:
        self.seconds = seconds
        self.peak = 0
        self.calls = 0
        self._running = 0
        self._lock = threading.Lock()

    def __call__(self, value: str) -> str:
        with self._lock:
            self._running += 1
            self.calls += 1
            self.peak = max(self.peak, self._running)
        time.sleep(self.seconds)
        with self._lock:
            self._running -= 1
        return value


@pytest.mark.parametrize("kind", list(HashKind))
async def test_parallel_hashes_never_exceed_the_slots(kind: HashKind) -> None:
    probe = ConcurrencyProbe()
    results = await asyncio.gather(*(run_hash(kind, probe, f"v{n}") for n in range(10)))
    assert results == [f"v{n}" for n in range(10)]
    assert probe.calls == 10
    assert probe.peak == 2


async def test_busy_slot_refuses_with_catalog_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hash_slots, "WAIT_SECONDS", 0.05)
    release = asyncio.Event()

    async def occupy() -> None:
        async with hash_slot(HashKind.ARGON2):
            await release.wait()

    holders = [asyncio.create_task(occupy()) for _ in range(2)]
    await asyncio.sleep(0)
    probe = ConcurrencyProbe()
    before = hash_busy_total.labels(kind="argon2")._value.get()
    try:
        with pytest.raises(HashBusyError) as refused:
            await run_hash(HashKind.ARGON2, probe, "x")
        assert refused.value.code == ERR_HASH_BUSY == "ERR-PLATFORM-015"
        assert refused.value.status_code == 429
        assert probe.calls == 0  # хэш не считался
        assert hash_busy_total.labels(kind="argon2")._value.get() == before + 1
        # Занятый argon2 не держит bcrypt: у видов свои места.
        assert await run_hash(HashKind.BCRYPT, probe, "y") == "y"
    finally:
        release.set()
        await asyncio.gather(*holders)
    # Места отпущены — следующий хэш идёт сразу.
    assert await run_hash(HashKind.ARGON2, probe, "z") == "z"


async def test_hash_inside_held_slot_does_not_wait_for_a_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Дверь занимает место до транзакции, verify внутри — в том же месте (без самоблокировки)."""
    monkeypatch.setattr(hash_slots, "ARGON2_CONCURRENCY", 1)
    monkeypatch.setattr(hash_slots, "WAIT_SECONDS", 0.05)
    probe = ConcurrencyProbe(seconds=0)
    async with hash_slot(HashKind.ARGON2):
        assert await run_hash(HashKind.ARGON2, probe, "a") == "a"
        assert await run_hash(HashKind.ARGON2, probe, "b") == "b"
        # Задача, порождённая внутри места, — другая: ждёт своего и не получает его.
        with pytest.raises(HashBusyError):
            await asyncio.create_task(run_hash(HashKind.ARGON2, probe, "x"))
    assert await run_hash(HashKind.ARGON2, probe, "c") == "c"


async def test_cancelled_waiter_returns_no_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запрос, оборванный клиентом в очереди, места не уносит."""
    monkeypatch.setattr(hash_slots, "ARGON2_CONCURRENCY", 1)
    release = asyncio.Event()

    async def occupy() -> None:
        async with hash_slot(HashKind.ARGON2):
            await release.wait()

    holder = asyncio.create_task(occupy())
    await asyncio.sleep(0)
    waiter = asyncio.create_task(run_hash(HashKind.ARGON2, ConcurrencyProbe(0), "w"))
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await holder
    assert await run_hash(HashKind.ARGON2, ConcurrencyProbe(0), "ok") == "ok"
