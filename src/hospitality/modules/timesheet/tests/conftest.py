"""Фикстуры тестов модуля timesheet (spec 0096 §10) — канон
`modules/feedback/tests/conftest.py`: общие DB-фикстуры реимпортируются из `tests/conftest.py`.

Отель с табелем и Fake-источником отметок в порту; второй отель — для изоляции.

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная
фикстура — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Protocol

import pytest

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant, TenantMembership, User
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.time_clock import (
    ClockPunch,
    TerminalFailure,
    TerminalState,
    TimeClockPort,
)
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    fake_time_clock,
    migrated_database_name,
)


class TerminalJournal(TimeClockPort, Protocol):
    """Fake-источник в порту (`tests/conftest.fake_time_clock`): адаптер модулю недоступен
    (контракт 2 import-linter), тесту нужны ещё и правки «терминалов»: `publish` — «терминал
    записал отметки», остальное — состояние терминалов для наблюдения (#1481)."""

    def publish(self, tenant_id: uuid.UUID, punches: Iterable[ClockPunch]) -> None: ...

    def add_terminal(self, tenant_id: uuid.UUID, key: str, name: str) -> TerminalState: ...

    def fail_terminal(
        self, tenant_id: uuid.UUID, key: str, failure: TerminalFailure | None
    ) -> TerminalState: ...

    def set_clock_drift(
        self, tenant_id: uuid.UUID, key: str, seconds: int | None
    ) -> TerminalState: ...

    def remove_terminal(self, tenant_id: uuid.UUID, key: str) -> None: ...

    def clear_journal(self, tenant_id: uuid.UUID) -> None: ...


@dataclass(frozen=True)
class Hotel:
    tenant_id: uuid.UUID
    member_id: uuid.UUID


async def configure(tenant_id: uuid.UUID, *, enabled: bool = True) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                timesheet_enabled=enabled,
            ),
        )


async def make_hotel(slug: str, *, enabled: bool = True) -> Hotel:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        user = User(display_name="Ведущая табель")
        session.add_all([tenant, user])
        await session.flush()
        session.add(
            TenantMembership(user_id=user.id, tenant_id=tenant.id, role_key=StaffRole.STAFF)
        )
        tenant_id, user_id = tenant.id, user.id
    await configure(tenant_id, enabled=enabled)
    return Hotel(tenant_id=tenant_id, member_id=user_id)


@pytest.fixture
async def hotel(canonical_database: None) -> AsyncIterator[Hotel]:
    yield await make_hotel("timesheet-hotel")


@pytest.fixture
async def other_hotel(canonical_database: None) -> AsyncIterator[Hotel]:
    yield await make_hotel("timesheet-other")
