"""Журнал лимитов и справочники (spec 0093 §3, §6, §11 «Журнал лимитов»): только вставка,
перенос — пара строк с нулевой суммой, приведение даты к периоду, распорядители."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.tests.conftest import MAY, Hotel, configure, member, set_limit
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context


def test_journal_has_no_edit_or_delete() -> None:
    """Ошибку исправляет новая строка: в публичном контракте нет ни правки, ни удаления."""
    journal_calls = {
        name for name in budgets_api.__all__ if "limit" in name.lower() or "alloc" in name.lower()
    }
    assert journal_calls == {
        "add_limit",
        "list_allocations",
        "AllocationKind",
        "AllocationRead",
        "LimitInput",
        "allocation_labels",
    }
    with pytest.raises(ValidationError):
        budgets_api.LimitInput(
            department_id=uuid.uuid4(), period=MAY, amount=Decimal("0"), reason="Опечатка"
        )


async def test_limit_row_is_normalized_to_period_and_reason_is_kept(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, period="quarter")
    row = await set_limit(hotel, hotel.kitchen, "1200.5", date(2027, 5, 20))

    assert row.period_start == date(2027, 4, 1)
    assert row.kind is budgets_api.AllocationKind.LIMIT
    assert row.amount == Decimal("1200.50")
    assert row.reason == "Приказ о бюджете"
    assert row.created_by_id == hotel.controller.user_id


async def test_transfer_is_a_pair_with_zero_sum(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    with tenant_context(hotel.tenant_id):
        given, taken = await budgets_api.transfer(
            hotel.controller,
            budgets_api.TransferInput(
                from_department_id=hotel.kitchen,
                to_department_id=hotel.housekeeping,
                period=MAY,
                amount=Decimal("300"),
                reason="Ремонт прачечной",
            ),
        )
        journal = await budgets_api.list_allocations(hotel.viewer)
        same = budgets_api.TransferInput(
            from_department_id=hotel.kitchen,
            to_department_id=hotel.kitchen,
            period=MAY,
            amount=Decimal("1"),
            reason="Сам себе",
        )
        with pytest.raises(AppError) as error:
            await budgets_api.transfer(hotel.controller, same)

    assert given.transfer_id == taken.transfer_id is not None
    assert given.amount + taken.amount == 0
    assert {given.kind, taken.kind} == {budgets_api.AllocationKind.TRANSFER}
    assert len(journal) == 3
    assert error.value.code == VALIDATION_ERROR_CODE


async def test_only_controller_writes_journal_and_directories(hotel: Hotel) -> None:
    for staff in (hotel.viewer, hotel.owner, hotel.manager):
        with tenant_context(hotel.tenant_id):
            with pytest.raises(AppError) as limit:
                await budgets_api.add_limit(
                    staff,
                    budgets_api.LimitInput(
                        department_id=hotel.kitchen, period=MAY, amount=Decimal("1"), reason="Я"
                    ),
                )
            with pytest.raises(AppError) as department:
                await budgets_api.create_department(staff, budgets_api.NameInput(name="Моё"))
        assert limit.value.code == department.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_directory_names_are_unique_and_owners_limited(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as twin:
            await budgets_api.create_department(
                hotel.controller, budgets_api.NameInput(name=" Кухня ")
            )
        crowd = [hotel.owner.user_id] + [
            (await member(hotel.tenant_id, "hotel-budgets")).user_id for _ in range(5)
        ]
        with pytest.raises(AppError) as too_many:
            await budgets_api.set_department_owners(hotel.controller, hotel.kitchen, crowd)
        with pytest.raises(AppError) as stranger:
            await budgets_api.set_department_owners(hotel.controller, hotel.kitchen, [uuid.uuid4()])
        replaced = await budgets_api.set_department_owners(
            hotel.controller, hotel.kitchen, crowd[1:3]
        )
    assert twin.value.code == too_many.value.code == stranger.value.code == VALIDATION_ERROR_CODE
    assert set(replaced.owner_ids) == set(crowd[1:3])


async def test_limit_is_not_set_for_inactive_department(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await budgets_api.update_department(
            hotel.controller,
            hotel.housekeeping,
            budgets_api.NameInput(name="Хозслужба"),
            is_active=False,
        )
    with pytest.raises(AppError) as error:
        await set_limit(hotel, hotel.housekeeping, "100")
    assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE
