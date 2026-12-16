"""Фикстуры тестов модуля billing (spec 0097 §5) — канон `modules/feedback/tests/conftest.py`:
общие DB-фикстуры реимпортируются из `tests/conftest.py`.

Часы модуля подменяются (`clock`): «сегодня» отеля решает, какой месяц закончился и с какого
можно начать тариф. Отель — в Алматы (UTC+5), тариф — выдуманный.

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from hospitality.modules.billing import api as billing_api
from hospitality.modules.billing import periods
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    migrated_database_name,
)

JANUARY = date(2027, 1, 1)
FEBRUARY = date(2027, 2, 1)


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """«Сейчас» модуля — 10 февраля 2027, 11:00 в Алматы."""
    fake = Clock(datetime(2027, 2, 10, 6, 0, tzinfo=UTC))
    monkeypatch.setattr(periods, "utc_now", fake)
    return fake


async def make_hotel(slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=f"Отель {slug}")
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
            ),
        )
    return tenant_id


@pytest.fixture
async def hotel(canonical_database: None) -> uuid.UUID:
    return await make_hotel("billing-hotel")


def plan(starts_on: date = JANUARY, **changes: object) -> billing_api.BillingPlanCreate:
    """Выдуманный тариф: 40 номеров по 1000, $20 включено, $1 сверх — 500."""
    values: dict[str, object] = {
        "starts_on": starts_on,
        "currency": "KZT",
        "room_count": 40,
        "price_per_room": Decimal("1000"),
        "included_llm_usd": Decimal("20"),
        "price_per_extra_llm_usd": Decimal("500"),
    }
    return billing_api.BillingPlanCreate.model_validate(values | changes)


async def january_plan(hotel: uuid.UUID, clock: Clock, **changes: object) -> None:
    """Тариф с января, записанный в январе: задним числом его не записать."""
    real_now = clock.now
    clock.now = datetime(2027, 1, 5, 6, 0, tzinfo=UTC)
    with tenant_context(hotel):
        await billing_api.add_plan(plan(JANUARY, **changes))
    clock.now = real_now


async def usage(
    month: date = JANUARY, *, stays: int = 7, llm: dict[str, str] | None = None
) -> billing_api.UsageCounts:
    """Счётчики месяца за его настоящее окно (внутри `tenant_context`)."""
    window = await billing_api.month_window(month)
    return billing_api.UsageCounts(
        period_start=window.start,
        period_end=window.end,
        stays=stays,
        guest_dialogues=5,
        requests=12,
        staff_accounts=9,
        llm_usd_by_purpose={
            key: Decimal(value) for key, value in (llm or {"guest": "30.004"}).items()
        },
    )
