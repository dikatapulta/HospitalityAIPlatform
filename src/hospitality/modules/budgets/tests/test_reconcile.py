"""«Сверка» и «Названия из учёта» (spec 0093 §7): отнести, подтвердить, «Это не закупка»,
«Запомнить», подсказка следующим оплатам, давние неоплаченные и расхождения сумм, права.
"""

# ruff: noqa: F811

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import update

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.models import Purchase
from hospitality.modules.budgets.tests.conftest import (
    NOW,
    Hotel,
    draft_purchase,
    finish,
    numbers,
    send,
)
from hospitality.modules.budgets.tests.test_expenses import (
    approved_purchase,
    payments,
    upload,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

KIND = budgets_api.NameMapKind
STATE = budgets_api.ExpenseState


async def unassigned(hotel: Hotel) -> tuple[budgets_api.ExpenseRead, ...]:
    with tenant_context(hotel.tenant_id):
        return (await budgets_api.list_reconciliation(hotel.controller)).unassigned


async def test_assign_counts_by_payment_date_and_remember_prefills_next(
    hotel: Hotel, fake_accounting: object
) -> None:
    await upload(hotel, payments("00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,Кухня (учёт),"))
    (row,) = await unassigned(hotel)
    assert (row.state, row.department_id, row.counterparty) == (STATE.OPEN, None, "ИП Ахметов")
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("0.00")
    with tenant_context(hotel.tenant_id):
        done = await budgets_api.assign_expense(
            hotel.controller,
            row.id,
            budgets_api.AssignInput(department_id=hotel.kitchen, remember=True),
        )
    assert (done.state, done.department_id) == (STATE.DEPARTMENT, hotel.kitchen)
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("90.00")
    await upload(
        hotel,
        payments(
            "00016,2027-05-12,40.00,ИП Ахметов,Канцтовары,Кухня (учёт),",
            "00017,2027-04-30,10.00,ИП Ахметов,Канцтовары,Кухня (учёт),",
            "00018,2026-12-30,5.00,ИП Ахметов,Канцтовары,Кухня (учёт),",
        ),
    )
    suggested = await unassigned(hotel)
    assert [(item.external_id, item.department_id) for item in suggested] == [
        ("00018", hotel.kitchen),
        ("00017", hotel.kitchen),
        ("00016", hotel.kitchen),
    ]
    with tenant_context(hotel.tenant_id):
        for item in suggested:
            await budgets_api.confirm_expense(hotel.controller, item.id)
    # Охват по умолчанию — с начала года (§9): апрельская входит, декабрьская прошлого года — нет.
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("140.00")
    assert await unassigned(hotel) == ()


async def test_dismiss_and_repeat_are_wrong_state(hotel: Hotel, fake_accounting: object) -> None:
    await upload(hotel, payments("00015,2027-05-11,90.00,Налоговая,Налог,,"))
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id):
        dismissed = await budgets_api.dismiss_expense(hotel.controller, row.id)
        assert dismissed.state is STATE.NOT_PURCHASE
        for again in (
            budgets_api.dismiss_expense(hotel.controller, row.id),
            budgets_api.confirm_expense(hotel.controller, row.id),
            budgets_api.assign_expense(
                hotel.controller, row.id, budgets_api.AssignInput(department_id=hotel.kitchen)
            ),
        ):
            with pytest.raises(AppError) as error:
                await again
            assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("0.00")


async def test_confirm_without_suggestion_is_wrong_state(
    hotel: Hotel, fake_accounting: object
) -> None:
    await upload(hotel, payments("00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,Неизвестно,"))
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await budgets_api.confirm_expense(hotel.controller, row.id)
    assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE


async def test_name_maps_suggest_waiting_rows_and_list_unmapped(
    hotel: Hotel, fake_accounting: object
) -> None:
    with tenant_context(hotel.tenant_id):
        article = await budgets_api.create_article(
            hotel.controller, budgets_api.NameInput(name="Канцтовары")
        )
    await upload(
        hotel,
        payments(
            "00015,2027-05-11,90.00,ИП Ахметов,Бумага,Хозяйственная служба,Офис",
            "00016,2027-05-12,30.00,ИП Ахметов,Ручки,Ресторан,",
        ),
    )
    with tenant_context(hotel.tenant_id):
        names = await budgets_api.list_name_maps(hotel.controller)
        assert (names.unmapped_departments, names.unmapped_articles) == (
            ("Хозяйственная служба", "Ресторан"),
            ("Офис",),
        )
        department_map = await budgets_api.set_name_map(
            hotel.controller,
            budgets_api.NameMapInput(
                kind=KIND.DEPARTMENT,
                source_name="  Хозяйственная   служба ",
                target_id=hotel.housekeeping,
            ),
        )
        await budgets_api.set_name_map(
            hotel.controller,
            budgets_api.NameMapInput(kind=KIND.ARTICLE, source_name="Офис", target_id=article.id),
        )
        first, second = (await budgets_api.list_reconciliation(hotel.controller)).unassigned
        assert (first.department_id, first.article_id) == (hotel.housekeeping, article.id)
        assert second.department_id is None
        names = await budgets_api.list_name_maps(hotel.controller)
        assert [(item.kind, item.source_name) for item in names.maps] == [
            (KIND.ARTICLE, "Офис"),
            (KIND.DEPARTMENT, "Хозяйственная служба"),
        ]
        assert names.unmapped_departments == ("Ресторан",)
        await budgets_api.delete_name_map(hotel.controller, department_map.id)
        first, _ = (await budgets_api.list_reconciliation(hotel.controller)).unassigned
    assert (first.department_id, first.article_id) == (None, article.id)


async def test_old_unpaid_and_amount_mismatch(hotel: Hotel, fake_accounting: object) -> None:
    await approved_purchase(hotel, "600", number="СЗ-2027/14")
    await approved_purchase(hotel, "200", number="СЗ-2027/15")
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(Purchase)
                .where(Purchase.memo_number == "СЗ-2027/14")
                .values(approved_at=NOW - timedelta(days=31))
            )
    await upload(hotel, payments("00020,2027-05-14,250.00,ТОО Чистота,СЗ-2027/15,,"))
    with tenant_context(hotel.tenant_id):
        reconciliation = await budgets_api.list_reconciliation(hotel.controller)
    assert [(row.memo_number, row.paid) for row in reconciliation.approved_unpaid] == [
        ("СЗ-2027/14", Decimal("0"))
    ]
    assert [(row.memo_number, row.paid) for row in reconciliation.amount_mismatch] == [
        ("СЗ-2027/15", Decimal("250.00"))
    ]


async def test_paid_while_pending_then_not_approved_is_a_mismatch(
    hotel: Hotel, fake_accounting: object
) -> None:
    """Оплатили записку на подписи, а её не одобрили: в числах оплаты нет — она в «Сверке»."""
    memo_id = await draft_purchase(hotel, "600")
    await send(hotel, memo_id)
    result = await upload(hotel, payments("00014,2027-05-10,250.00,ТОО Чистота,СЗ-2027/14,,"))
    assert result.matched == 1
    with tenant_context(hotel.tenant_id):
        assert (await budgets_api.list_reconciliation(hotel.controller)).amount_mismatch == ()
    await finish(hotel, memo_id, budgets_api.MemoOutcome.NOT_APPROVED)
    assert (await numbers(hotel, hotel.kitchen)).paid == Decimal("0.00")
    with tenant_context(hotel.tenant_id):
        (row,) = (await budgets_api.list_reconciliation(hotel.controller)).amount_mismatch
    assert (row.state, row.paid) == (budgets_api.PurchaseState.RELEASED, Decimal("250.00"))


@pytest.mark.parametrize("who", ["viewer", "owner"])
async def test_reconciliation_is_controllers_only(
    hotel: Hotel, fake_accounting: object, who: str
) -> None:
    staff = getattr(hotel, who)
    with tenant_context(hotel.tenant_id):
        for call in (
            budgets_api.list_reconciliation(staff),
            budgets_api.list_name_maps(staff),
            budgets_api.set_name_map(
                staff,
                budgets_api.NameMapInput(
                    kind=KIND.DEPARTMENT, source_name="Кухня", target_id=hotel.kitchen
                ),
            ),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_assign_to_inactive_department_is_refused(
    hotel: Hotel, fake_accounting: object
) -> None:
    await upload(hotel, payments("00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,,"))
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id):
        await budgets_api.update_department(
            hotel.controller, hotel.kitchen, budgets_api.NameInput(name="Кухня"), is_active=False
        )
        with pytest.raises(AppError) as error:
            await budgets_api.assign_expense(
                hotel.controller, row.id, budgets_api.AssignInput(department_id=hotel.kitchen)
            )
    assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE
