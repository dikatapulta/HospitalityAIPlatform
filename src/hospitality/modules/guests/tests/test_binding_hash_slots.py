"""Ввод кода заселения под местами bcrypt (#1765, `shared/hash_slots.py`).

bcrypt идёт вне транзакции и не больше двух разом на процесс; код, перевыпущенный во
время проверки, не привязывает. Счётчик — в подменённом `bcrypt.checkpw`.
"""

from __future__ import annotations

import asyncio
import threading
import uuid

import bcrypt
import pytest

from hospitality.modules.guests import service
from hospitality.modules.guests.api import (
    GuestSessionStart,
    count_stay_sessions,
    reissue_access_code,
    start_guest_session,
)
from hospitality.modules.guests.tests.conftest import check_in_room
from hospitality.shared import hash_slots
from hospitality.shared.db import get_engine
from hospitality.shared.hash_slots import HashBusyError, HashKind, hash_slot
from hospitality.shared.tenancy import tenant_context

_real_checkpw = bcrypt.checkpw


class ProbeCheckpw:
    """`bcrypt.checkpw` с подсчётом: пик одновременных и соединения базы на руках."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = 0
        self.peak = 0
        self.connections: list[int] = []

    def __call__(self, password: bytes, hashed: bytes) -> bool:
        with self._lock:
            self._running += 1
            self.peak = max(self.peak, self._running)
            self.connections.append(get_engine().sync_engine.pool.checkedout())  # type: ignore[attr-defined]
        try:
            return _real_checkpw(password, hashed)
        finally:
            with self._lock:
                self._running -= 1


def _start(code: str, room: str = "101") -> GuestSessionStart:
    return GuestSessionStart(
        room_number=room,
        code=code,
        identity_external_id=str(uuid.uuid4()),
        consent_version="v1",
    )


async def test_bcrypt_holds_no_database_connection(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    result = await check_in_room(tenant_a)
    probe = ProbeCheckpw()
    monkeypatch.setattr(bcrypt, "checkpw", probe)
    with tenant_context(tenant_a):
        assert await start_guest_session(_start(result.access_code)) is not None
        assert await start_guest_session(_start("000000")) is None
        assert await start_guest_session(_start(result.access_code, room="999")) is None
    assert probe.connections == [0, 0, 0]


async def test_parallel_code_entries_run_two_bcrypt_at_most(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    result = await check_in_room(tenant_a)
    probe = ProbeCheckpw()
    monkeypatch.setattr(bcrypt, "checkpw", probe)
    with tenant_context(tenant_a):
        grants = await asyncio.gather(
            *(start_guest_session(_start(result.access_code)) for _ in range(4)),
            *(start_guest_session(_start("000000")) for _ in range(4)),
        )
    assert [grant is not None for grant in grants] == [True] * 4 + [False] * 4
    assert probe.peak == hash_slots.BCRYPT_CONCURRENCY


async def test_code_reissued_during_check_does_not_bind(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Код подошёл, но пока шёл bcrypt, ресепшен его перевыпустил — привязки нет."""
    tenant_a, _ = two_tenants
    result = await check_in_room(tenant_a)
    real_verify = service._bcrypt_verify

    async def verify_while_reissued(code: str, code_hash: str) -> bool:
        await reissue_access_code(result.stay.id)
        return await real_verify(code, code_hash)

    monkeypatch.setattr(service, "_bcrypt_verify", verify_while_reissued)
    with tenant_context(tenant_a):
        assert await start_guest_session(_start(result.access_code)) is None
        assert await count_stay_sessions(result.stay.id) == 0


async def test_busy_bcrypt_refuses_the_entry(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    result = await check_in_room(tenant_a)
    monkeypatch.setattr(hash_slots, "WAIT_SECONDS", 0.05)
    release = asyncio.Event()

    async def occupy() -> None:
        async with hash_slot(HashKind.BCRYPT):
            await release.wait()

    holders = [asyncio.create_task(occupy()) for _ in range(hash_slots.BCRYPT_CONCURRENCY)]
    await asyncio.sleep(0)
    try:
        with tenant_context(tenant_a), pytest.raises(HashBusyError):
            await start_guest_session(_start(result.access_code))
    finally:
        release.set()
        await asyncio.gather(*holders)
    with tenant_context(tenant_a):
        assert await count_stay_sessions(result.stay.id) == 0
