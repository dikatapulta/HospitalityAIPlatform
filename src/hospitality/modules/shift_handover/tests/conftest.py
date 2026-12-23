"""Фикстуры тестов модуля shift_handover (spec 0103 §11) — канон
`modules/budgets/tests/conftest.py`: общие DB-фикстуры реимпортируются из `tests/conftest.py`.

Отель с включённой передачей смены и выдуманными банками (в коде и тестах банков отеля нет,
§9): двое на ресепшене, старший ресепшена, менеджер и горничная — у неё раздела нет. Сотрудники —
прямо в базе (`create_staff_user`): вход кабинета здесь не проверяется. «Сейчас» заморожено
(`NOW`) — середина дневной смены, далеко от границ смен при любом поясе Алматы.

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    fake_file_storage,
    migrated_database_name,
)
from tests.test_staff_auth import create_staff_user

NOW = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)  # 11:30–12:30 в Алматы: дневная смена
TODAY = date(2026, 12, 10)
PAST = date(2026, 12, 1)
BANKS = ("Банк Альфа", "Банк Бета", "Банк Гамма")
RECEPTION = (RECEPTION_SERVICE_KEY,)


@dataclass(frozen=True)
class Hotel:
    tenant_id: uuid.UUID
    desk: StaffContext  # ресепшен, уровень staff
    second_desk: StaffContext
    senior: StaffContext  # старший ресепшена
    manager: StaffContext
    maid: StaffContext  # служба уборки — раздела нет


@pytest.fixture
def frozen_now() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.modules.shift_handover.service.utc_now", lambda: NOW)
        yield


async def configure(tenant_id: uuid.UUID, **handover: Any) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "shift_handover": {"enabled": True, "banks": BANKS, **handover},
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def member(
    tenant_id: uuid.UUID,
    slug: str,
    role: StaffRole = StaffRole.STAFF,
    services: Sequence[str] = RECEPTION,
) -> StaffContext:
    login = f"u{uuid.uuid4().hex[:10]}"
    user_id = await create_staff_user(login, tenant_id=tenant_id, role=role, service_keys=services)
    return StaffContext(
        tenant_id=tenant_id,
        role_key=role,
        service_keys=frozenset(services),
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name="Сотрудник",
        is_platform_admin=False,
        tenant_slug=slug,
        tenant_name=slug,
        login=login,
    )


async def make_hotel(slug: str) -> Hotel:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
    await configure(tenant_id)
    return Hotel(
        tenant_id=tenant_id,
        desk=await member(tenant_id, slug),
        second_desk=await member(tenant_id, slug),
        senior=await member(tenant_id, slug, StaffRole.SENIOR),
        manager=await member(tenant_id, slug, StaffRole.MANAGER, services=()),
        maid=await member(tenant_id, slug, services=("housekeeping",)),
    )


@pytest.fixture
async def hotel(canonical_database: None, fake_file_storage: object, frozen_now: None) -> Hotel:
    return await make_hotel("hotel-handover")


async def fill(
    hotel: Hotel, handover_id: uuid.UUID, values: dict[str, str], staff: StaffContext | None = None
) -> handover_api.HandoverRead:
    """Вписать поля черновика по одному, как на стойке; вернуть последний ответ сервера."""
    read = None
    with tenant_context(hotel.tenant_id):
        for name, value in values.items():
            read = await handover_api.save_field(
                staff or hotel.desk, handover_id, handover_api.FieldChange(name=name, value=value)
            )
    assert read is not None
    return read
