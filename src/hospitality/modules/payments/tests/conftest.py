"""Фикстуры тестов модуля payments (spec 0112 §8) — канон `modules/billing/tests/conftest.py`:
общие DB-фикстуры реимпортируются из `tests/conftest.py`.

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from typing import Protocol

import pytest

from hospitality.modules.payments import api as payments_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.payments import PaymentCapability, PaymentCreate, PaymentLink
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    fake_payments,
    migrated_database_name,
)

ORDER_TOTAL = 572_000


class SignedNotification(Protocol):
    @property
    def body(self) -> bytes: ...

    @property
    def headers(self) -> dict[str, str]: ...


class FakePayment(Protocol):
    @property
    def request(self) -> PaymentCreate: ...


class FakePayments(Protocol):
    """Fake-провайдер из фикстуры `fake_payments` — модуль не импортирует `integrations`
    и в тестах (контракт import-linter); канон `modules/memos/tests/test_attachments.py`."""

    backend: str
    capabilities: frozenset[PaymentCapability]
    unavailable: bool
    create_calls: int

    async def create_payment(self, request: PaymentCreate) -> PaymentLink: ...

    def pay(self, provider_payment_id: str) -> SignedNotification: ...

    def decline(self, provider_payment_id: str) -> SignedNotification: ...

    def payment(self, provider_payment_id: str) -> FakePayment: ...

    def provider_id_for(self, payment_id: uuid.UUID) -> str | None: ...

    def _sign(self, body: bytes) -> str: ...


@pytest.fixture
async def hotels(canonical_database: None) -> tuple[uuid.UUID, uuid.UUID]:
    """Два отеля с конфигом (сверка обходит только настроенные), «hotel-a» и «hotel-b»."""
    async with platform_session_scope() as session:
        tenant_a = Tenant(slug="hotel-a", name="Hotel A")
        tenant_b = Tenant(slug="hotel-b", name="Hotel B")
        session.add_all([tenant_a, tenant_b])
        await session.flush()
        ids = (tenant_a.id, tenant_b.id)
        for tenant_id in ids:
            await store_tenant_config(
                session,
                tenant_id,
                TenantConfig(
                    profile=HotelProfile(city="Almaty", country_code="KZ"),
                    timezone="Asia/Almaty",
                    default_language="ru",
                ),
            )
    return ids


def order_payment(
    reference_id: uuid.UUID | None = None, amount: int = ORDER_TOTAL
) -> payments_api.PaymentStart:
    return payments_api.PaymentStart(
        purpose=payments_api.PaymentPurpose.ROOM_SERVICE_ORDER,
        reference_id=reference_id or uuid.uuid4(),
        amount_minor=amount,
        currency="KZT",
        description="Заказ в номер #12",
        return_url="https://staging.example/g/hotel-a/512/menu#order=1",
    )
