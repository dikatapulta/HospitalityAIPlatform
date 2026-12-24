"""Вход сотрудника под местами argon2 (#1765, `shared/hash_slots.py`).

Пачка входов разом считает не больше двух argon2 одновременно и не держит соединений
базы сверх мест: место дверь занимает до резерва попытки и до транзакции. Не дождался
места — ERR-PLATFORM-015, бюджет попыток цел. Счётчик — в подменённом хэшере.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator

import pytest
from argon2 import PasswordHasher

from hospitality.platform import staff_credentials
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_auth import ERR_AUTH_INVALID_CREDENTIALS, login
from hospitality.platform.staff_superadmin import superadmin_login
from hospitality.shared import hash_slots
from hospitality.shared.config import get_settings
from hospitality.shared.db import get_engine, platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.hash_slots import ERR_HASH_BUSY, HashBusyError, HashKind, hash_slot
from tests.test_staff_auth import (
    PASSWORD,
    _counting_redis,
    _unique_ip,
    create_staff_user,
    spent_scopes,
    unique_login,
)


class ProbeHasher:
    """argon2 с подсчётом: пик одновременных verify и соединений базы на руках в этот миг."""

    def __init__(self) -> None:
        self._real = PasswordHasher()
        self._lock = threading.Lock()
        self._running = 0
        self.peak = 0
        self.peak_connections = 0

    def hash(self, password: str) -> str:
        return self._real.hash(password)

    def verify(self, secret_hash: str, password: str) -> bool:
        with self._lock:
            self._running += 1
            self.peak = max(self.peak, self._running)
            checked_out = get_engine().sync_engine.pool.checkedout()  # type: ignore[attr-defined]
            self.peak_connections = max(self.peak_connections, checked_out)
        try:
            return self._real.verify(secret_hash, password)
        finally:
            with self._lock:
                self._running -= 1


@pytest.fixture
async def tenant(canonical_database: None) -> Tenant:
    async with platform_session_scope() as session:
        row = Tenant(slug="hotel-a", name="Hotel A")
        session.add(row)
        await session.flush()
        return row


@contextlib.asynccontextmanager
async def occupied_argon2(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Оба места argon2 заняты чужими входами; ожидание места — 50 мс."""
    monkeypatch.setattr(hash_slots, "WAIT_SECONDS", 0.05)
    release = asyncio.Event()

    async def occupy() -> None:
        async with hash_slot(HashKind.ARGON2):
            await release.wait()

    holders = [asyncio.create_task(occupy()) for _ in range(hash_slots.ARGON2_CONCURRENCY)]
    await asyncio.sleep(0)
    try:
        yield
    finally:
        release.set()
        await asyncio.gather(*holders)


async def _outcome(tenant: Tenant, staff_login: str, password: str) -> str:
    try:
        await login(tenant.id, staff_login, password, client_ip=_unique_ip())
    except AppError as error:
        return error.code
    return "ok"


async def test_parallel_logins_hold_two_argon2_and_no_extra_connections(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    staff_login = unique_login()
    await create_staff_user(staff_login, tenant_id=tenant.id, role=StaffRole.STAFF)
    probe = ProbeHasher()
    monkeypatch.setattr(staff_credentials, "_password_hasher", probe)
    _counting_redis(monkeypatch, account=60, ip=60)
    try:
        outcomes = await asyncio.gather(
            *(_outcome(tenant, staff_login, PASSWORD) for _ in range(4)),
            # Выдуманный логин тоже считает argon2 (выравнивание времени) — тоже под местом.
            *(_outcome(tenant, unique_login(), PASSWORD) for _ in range(4)),
        )
    finally:
        get_settings.cache_clear()
    assert outcomes == ["ok"] * 4 + [ERR_AUTH_INVALID_CREDENTIALS] * 4
    assert probe.peak == hash_slots.ARGON2_CONCURRENCY
    # Ждущие места соединения не держат: на руках — только у считающих.
    assert probe.peak_connections <= hash_slots.ARGON2_CONCURRENCY


async def test_busy_login_refuses_without_spending_budget(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    staff_login = unique_login()
    await create_staff_user(staff_login, tenant_id=tenant.id, role=StaffRole.STAFF)
    fake_redis = _counting_redis(monkeypatch, account=3, ip=60)
    try:
        async with occupied_argon2(monkeypatch):
            with pytest.raises(HashBusyError) as refused:
                await login(tenant.id, staff_login, PASSWORD, client_ip=_unique_ip())
            with pytest.raises(HashBusyError):
                await superadmin_login(
                    tenant.id, staff_login, PASSWORD, "000000", client_ip=_unique_ip()
                )
    finally:
        get_settings.cache_clear()
    assert refused.value.code == ERR_HASH_BUSY
    assert refused.value.status_code == 429
    # Резерва не было вовсе: место занимается до него.
    assert fake_redis.counters == {}
    assert spent_scopes(fake_redis) == set()
