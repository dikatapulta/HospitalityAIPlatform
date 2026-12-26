"""«Сверка» и «Названия из учёта» (spec 0093 §7): отнести, подтвердить, «Это не закупка»,
«Запомнить», подсказка следующим оплатам, «Вернуть в сверку», давние неоплаченные и
расхождения сумм, «Куда ушли деньги» с оплатами, права и гонка двух решений.
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.expenses import lock_departments
from hospitality.modules.budgets.models import BudgetAlert, ExpenseFact, Purchase
from hospitality.modules.budgets.tests.conftest import (
    NOW,
    Hotel,
    draft_purchase,
    finish,
    numbers,
    send,
    set_limit,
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


async def test_reopen_takes_the_money_back_and_waits_with_todays_suggestion(
    hotel: Hotel, fake_accounting: object
) -> None:
    """Отнесли не туда — «Вернуть в сверку»: из «Оплачено» ушла, ждёт с нынешней подсказкой."""
    await upload(hotel, payments("00015,2027-05-11,90.00,ИП Ахметов,Канцтовары,Кухня (учёт),"))
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id):
        await budgets_api.assign_expense(
            hotel.controller, row.id, budgets_api.AssignInput(department_id=hotel.housekeeping)
        )
        (done,) = (await budgets_api.list_reconciliation(hotel.controller)).resolved
        assert (done.id, done.state) == (row.id, STATE.DEPARTMENT)
        await budgets_api.set_name_map(
            hotel.controller,
            budgets_api.NameMapInput(
                kind=KIND.DEPARTMENT, source_name="Кухня (учёт)", target_id=hotel.kitchen
            ),
        )
        back = await budgets_api.reopen_expense(hotel.controller, row.id)
        assert (back.state, back.department_id, back.resolved_at) == (
            STATE.OPEN,
            hotel.kitchen,
            None,
        )
        assert (await budgets_api.list_reconciliation(hotel.controller)).resolved == ()
        with pytest.raises(AppError) as error:
            await budgets_api.reopen_expense(hotel.controller, row.id)
        assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE
    assert (await numbers(hotel, hotel.housekeeping)).paid == Decimal("0.00")
    with tenant_context(hotel.tenant_id):
        await budgets_api.dismiss_expense(hotel.controller, row.id)
        back = await budgets_api.reopen_expense(hotel.controller, row.id)
        with pytest.raises(AppError) as error:
            await budgets_api.reopen_expense(hotel.viewer, row.id)
    assert (back.state, back.department_id) == (STATE.OPEN, hotel.kitchen)
    assert error.value.code == budgets_api.ERR_BUDGET_NOT_FOUND


async def test_payment_by_memo_number_is_not_reopened(
    hotel: Hotel, fake_accounting: object
) -> None:
    await approved_purchase(hotel, "600")
    await upload(hotel, payments("00014,2027-05-10,250.00,ТОО Чистота,СЗ-2027/14,,"))
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            expense_id = await session.scalar(select(ExpenseFact.id))
        assert expense_id is not None
        with pytest.raises(AppError) as error:
            await budgets_api.reopen_expense(hotel.controller, expense_id)
        assert (await budgets_api.list_reconciliation(hotel.controller)).resolved == ()
    assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE


async def test_reopening_a_refund_records_the_threshold(
    hotel: Hotel, fake_accounting: object
) -> None:
    """Возврат поставщика уменьшал расход; вернули его в сверку — расход вырос через порог."""
    await set_limit(hotel, hotel.kitchen, "1000")
    await approved_purchase(hotel, "850")
    await upload(hotel, payments("00030,2027-05-12,-200.00,ТОО Чистота,Возврат,,"))
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id):
        await budgets_api.assign_expense(
            hotel.controller, row.id, budgets_api.AssignInput(department_id=hotel.kitchen)
        )
        async with session_scope() as session:
            await session.execute(delete(BudgetAlert))
        await budgets_api.reopen_expense(hotel.controller, row.id)
        async with session_scope() as session:
            assert list(await session.scalars(select(BudgetAlert.threshold))) == [80]


@pytest.mark.parametrize("colleague", ["dismiss", "assign"])
async def test_confirm_sees_the_decision_made_while_it_waited(
    hotel: Hotel, fake_accounting: object, colleague: str
) -> None:
    """«Подтвердить» прочитал строку и ждёт подразделение, а коллега решил её по-своему:
    отказ, а не 500 («Это не закупка») и не ложное «готово» (другое подразделение)."""
    with tenant_context(hotel.tenant_id):
        laundry = await budgets_api.create_department(
            hotel.controller, budgets_api.NameInput(name="Прачечная")
        )
        await budgets_api.set_name_map(
            hotel.controller,
            budgets_api.NameMapInput(
                kind=KIND.DEPARTMENT, source_name="Кухня (учёт)", target_id=hotel.kitchen
            ),
        )
    await upload(hotel, payments("00015,2027-05-11,90.00,Налоговая,Налог,Кухня (учёт),"))
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await lock_departments(session, [hotel.kitchen])
            confirm = asyncio.create_task(budgets_api.confirm_expense(hotel.controller, row.id))
            await asyncio.sleep(0.3)  # «Подтвердить» успевает упереться в блокировку
            assert not confirm.done()
            if colleague == "dismiss":
                await budgets_api.dismiss_expense(hotel.controller, row.id)
            else:
                await budgets_api.assign_expense(
                    hotel.controller, row.id, budgets_api.AssignInput(department_id=laundry.id)
                )
        with pytest.raises(AppError) as error:
            await confirm
        (done,) = (await budgets_api.list_reconciliation(hotel.controller)).resolved
    assert error.value.code == budgets_api.ERR_BUDGET_WRONG_STATE
    assert (done.state, done.department_id) == (
        (STATE.NOT_PURCHASE, None) if colleague == "dismiss" else (STATE.DEPARTMENT, laundry.id)
    )


async def test_spending_by_article_adds_up_to_the_numbers(
    hotel: Hotel, fake_accounting: object
) -> None:
    """«Куда ушли деньги» сходится с плитками: переплата, завершённая и оплата без записки."""
    with tenant_context(hotel.tenant_id):
        article = await budgets_api.create_article(
            hotel.controller, budgets_api.NameInput(name="Канцтовары")
        )
    await approved_purchase(hotel, "600", number="СЗ-2027/14")
    await approved_purchase(hotel, "200", number="СЗ-2027/15")
    await upload(
        hotel,
        payments(
            "00014,2027-05-10,100.00,ТОО Чистота,СЗ-2027/14,,",
            "00015,2027-05-10,250.00,ТОО Чистота,СЗ-2027/15,,",
            "00016,2027-05-11,900.00,ИП Ахметов,Бумага,,",
        ),
    )
    (row,) = await unassigned(hotel)
    with tenant_context(hotel.tenant_id):
        await budgets_api.assign_expense(
            hotel.controller,
            row.id,
            budgets_api.AssignInput(department_id=hotel.kitchen, article_id=article.id),
        )
        spending = await budgets_api.department_spending(hotel.owner, hotel.kitchen)
        listed = await budgets_api.list_purchases(hotel.owner)
        with pytest.raises(AppError):
            await budgets_api.department_spending(hotel.other_owner, hotel.kitchen)
    kitchen = await numbers(hotel, hotel.kitchen)
    assert [(item.article_id, item.amount) for item in spending] == [
        (article.id, Decimal("900.00")),
        (None, Decimal("850.00")),
    ]
    assert kitchen.committed + kitchen.paid == Decimal("1750.00")
    assert {item.memo_number: item.paid for item in listed} == {
        "СЗ-2027/14": Decimal("100.00"),
        "СЗ-2027/15": Decimal("250.00"),
    }
