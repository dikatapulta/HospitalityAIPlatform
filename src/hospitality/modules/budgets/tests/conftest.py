"""Фикстуры тестов модуля budgets (spec 0093 §11, PR 1) — канон
`modules/feedback/tests/conftest.py`: общие DB-фикстуры реимпортируются из
`tests/conftest.py`.

Отель с записками и бюджетами: контролёр, второй контролёр, наблюдатель, распорядитель
«Кухни», распорядитель «Хозслужбы» и менеджер без отметки. Сотрудники — прямо в базе
(`create_staff_user`): модулю нужны только учётка и отель, вход кабинета здесь не проверяется.
День отеля заморожен (`TODAY`): числа зависят от периода, а тест не должен краснеть 1-го числа.
Записка закупки — строка `memos` сырым SQL: модели модуля записок отсюда закрыты (R-5).

F811 отключён на файл: фикстура-параметр обязана называться как реимпортированная
фикстура — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text, update

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import BudgetAccess, StaffRole, Tenant, TenantMembership
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    fake_accounting,
    fake_file_storage,
    migrated_database_name,
)
from tests.test_staff_auth import create_staff_user

# 15 мая 2027, полдень в Алматы: месяц — май, квартал — второй.
NOW = datetime(2027, 5, 15, 7, 0, tzinfo=UTC)
TODAY = date(2027, 5, 15)
MAY = date(2027, 5, 1)


@dataclass(frozen=True)
class Hotel:
    tenant_id: uuid.UUID
    controller: StaffContext
    second_controller: StaffContext
    viewer: StaffContext
    owner: StaffContext  # распорядитель «Кухни»
    other_owner: StaffContext  # распорядитель «Хозслужбы»
    manager: StaffContext  # уровень manager без отметки
    kitchen: uuid.UUID
    housekeeping: uuid.UUID


@pytest.fixture
def frozen_now() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        for module in ("alerts", "periods", "purchases", "expenses", "reconcile"):
            patch.setattr(f"hospitality.modules.budgets.{module}.utc_now", lambda: NOW)
        yield


async def configure(tenant_id: uuid.UUID, **budgets: Any) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "memos_enabled": True,
            "budgets_enabled": True,
            "budgets": budgets,
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def member(
    tenant_id: uuid.UUID, slug: str, role: StaffRole = StaffRole.STAFF
) -> StaffContext:
    login = f"u{uuid.uuid4().hex[:10]}"
    user_id = await create_staff_user(login, tenant_id=tenant_id, role=role)
    return StaffContext(
        tenant_id=tenant_id,
        role_key=role,
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name="Сотрудник",
        is_platform_admin=False,
        tenant_slug=slug,
        tenant_name=slug,
        login=login,
    )


async def mark(staff: StaffContext, access: BudgetAccess | None) -> None:
    """Отметку ставит суперадмин (PR 2); здесь — прямо в базе, как хранителю в тестах архива."""
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == staff.user_id,
                TenantMembership.tenant_id == staff.tenant_id,
            )
            .values(budget_access=access)
        )


async def make_hotel(slug: str) -> Hotel:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
    await configure(tenant_id)
    staff = [await member(tenant_id, slug) for _ in range(5)]
    controller, second_controller, viewer, owner, other_owner = staff
    manager = await member(tenant_id, slug, StaffRole.MANAGER)
    await mark(controller, BudgetAccess.CONTROLLER)
    await mark(second_controller, BudgetAccess.CONTROLLER)
    await mark(viewer, BudgetAccess.VIEWER)
    with tenant_context(tenant_id):
        kitchen = await budgets_api.create_department(
            controller, budgets_api.NameInput(name="Кухня")
        )
        housekeeping = await budgets_api.create_department(
            controller, budgets_api.NameInput(name="Хозслужба")
        )
        await budgets_api.set_department_owners(controller, kitchen.id, [owner.user_id])
        await budgets_api.set_department_owners(controller, housekeeping.id, [other_owner.user_id])
    return Hotel(
        tenant_id=tenant_id,
        controller=controller,
        second_controller=second_controller,
        viewer=viewer,
        owner=owner,
        other_owner=other_owner,
        manager=manager,
        kitchen=kitchen.id,
        housekeeping=housekeeping.id,
    )


@pytest.fixture
async def hotel(canonical_database: None, fake_file_storage: object, frozen_now: None) -> Hotel:
    return await make_hotel("hotel-budgets")


async def set_limit(
    hotel: Hotel, department_id: uuid.UUID, amount: str, period: date = MAY
) -> budgets_api.AllocationRead:
    with tenant_context(hotel.tenant_id):
        return await budgets_api.add_limit(
            hotel.controller,
            budgets_api.LimitInput(
                department_id=department_id,
                period=period,
                amount=Decimal(amount),
                reason="Приказ о бюджете",
            ),
        )


async def new_memo(hotel: Hotel, author: StaffContext) -> uuid.UUID:
    """Черновик записки «О закупке» — строка `memos` без кода модуля записок."""
    memo_id = uuid.uuid4()
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO memos (id, tenant_id, kind, template_key, author_id,"
                    " title_ciphertext, body_ciphertext, status, created_at, updated_at)"
                    " VALUES (:id, :tenant, 'memo', 'purchase', :author, '\\x00', '\\x00',"
                    " 'draft', now(), now())"
                ),
                {"id": memo_id, "tenant": hotel.tenant_id, "author": author.user_id},
            )
    return memo_id


async def draft_purchase(
    hotel: Hotel,
    amount: str,
    *,
    author: StaffContext | None = None,
    department_id: uuid.UUID | None = None,
    article_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Черновик записки и закупка к ней; возвращает id записки."""
    staff = author or hotel.owner
    memo_id = await new_memo(hotel, staff)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await budgets_api.create_purchase(
                session,
                staff,
                memo_id,
                budgets_api.PurchaseInput(
                    department_id=department_id or hotel.kitchen,
                    article_id=article_id,
                    amount=Decimal(amount),
                    description="Банные полотенца",
                ),
            )
    return memo_id


async def send(
    hotel: Hotel, memo_id: uuid.UUID, *signers: StaffContext, number: str = "СЗ-2027/14"
) -> budgets_api.PurchaseRead | None:
    chosen = signers or (hotel.manager,)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await budgets_api.reserve_on_send(
                session,
                memo_id,
                memo_number=number,
                signer_ids=[staff.user_id for staff in chosen],
            )


async def finish(
    hotel: Hotel, memo_id: uuid.UUID, outcome: budgets_api.MemoOutcome
) -> budgets_api.PurchaseRead | None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await budgets_api.on_memo_status(session, memo_id, outcome)


async def numbers(hotel: Hotel, department_id: uuid.UUID) -> budgets_api.BudgetNumbers:
    with tenant_context(hotel.tenant_id):
        return await budgets_api.department_numbers(hotel.controller, department_id)
