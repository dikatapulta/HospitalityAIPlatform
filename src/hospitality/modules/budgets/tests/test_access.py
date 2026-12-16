"""Права (spec 0093 §6, §11 «Права»): чужое подразделение и уровень `manager` без отметки —
404; отметка снимается вместе с членством; чужой отель не виден через RLS."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.tests.conftest import Hotel, make_hotel, set_limit
from hospitality.platform.models import MembershipStatus, TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context


async def test_manager_without_mark_has_no_budgets(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        assert not await budgets_api.has_budget_access(hotel.manager)
        assert await budgets_api.list_departments(hotel.manager) == []
        assert await budgets_api.list_numbers(hotel.manager) == []
        with pytest.raises(AppError) as numbers:
            await budgets_api.department_numbers(hotel.manager, hotel.kitchen)
        with pytest.raises(AppError) as articles:
            await budgets_api.list_articles(hotel.manager)
    assert numbers.value.code == articles.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_owner_sees_only_own_department(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    with tenant_context(hotel.tenant_id):
        assert await budgets_api.has_budget_access(hotel.owner)
        own = await budgets_api.list_departments(hotel.owner)
        mine = await budgets_api.department_numbers(hotel.owner, hotel.kitchen)
        with pytest.raises(AppError) as foreign:
            await budgets_api.department_numbers(hotel.owner, hotel.housekeeping)
        with pytest.raises(AppError) as journal:
            await budgets_api.list_allocations(hotel.owner, department_id=hotel.housekeeping)

    assert [department.id for department in own] == [hotel.kitchen]
    assert mine.limit == 100
    assert foreign.value.code == journal.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_viewer_and_controller_see_all(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        for staff in (hotel.viewer, hotel.controller):
            departments = await budgets_api.list_departments(staff)
            assert {department.id for department in departments} == {
                hotel.kitchen,
                hotel.housekeeping,
            }


async def test_revoked_controller_loses_access_at_once(hotel: Hotel) -> None:
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == hotel.controller.user_id)
            .values(status=MembershipStatus.REVOKED)
        )
    with tenant_context(hotel.tenant_id):
        assert not await budgets_api.has_budget_access(hotel.controller)
        with pytest.raises(AppError) as error:
            await budgets_api.create_department(
                hotel.controller, budgets_api.NameInput(name="Новое")
            )
    assert error.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_other_hotel_is_isolated(hotel: Hotel) -> None:
    other = await make_hotel("hotel-budgets-2")
    await set_limit(hotel, hotel.kitchen, "100")

    with tenant_context(other.tenant_id):
        departments = await budgets_api.list_departments(other.controller)
        journal = await budgets_api.list_allocations(other.controller)
        with pytest.raises(AppError) as error:
            await budgets_api.department_numbers(other.controller, hotel.kitchen)

    assert {department.id for department in departments} == {other.kitchen, other.housekeeping}
    assert journal == []
    assert error.value.code == budgets_api.ERR_BUDGET_NOT_FOUND
