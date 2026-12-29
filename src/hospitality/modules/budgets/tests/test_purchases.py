"""Путь закупки (spec 0093 §4, §11 «Путь закупки», «Гонка»): исходы записки, повторы,
подписант, превышение при `overrun = controller`, «Закупка завершена» и две отправки на
один лимит."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.tests.conftest import (
    Hotel,
    configure,
    draft_purchase,
    finish,
    numbers,
    send,
    set_limit,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Outcome = budgets_api.MemoOutcome
State = budgets_api.PurchaseState


async def _code(call: object) -> str:
    assert asyncio.iscoroutine(call)
    with pytest.raises(AppError) as error:
        await call
    return error.value.code


@pytest.mark.parametrize(
    ("outcome", "state"),
    [(Outcome.APPROVED, State.APPROVED), (Outcome.NOT_APPROVED, State.RELEASED)],
)
async def test_memo_outcome_moves_purchase_and_repeat_changes_nothing(
    hotel: Hotel, outcome: budgets_api.MemoOutcome, state: budgets_api.PurchaseState
) -> None:
    await set_limit(hotel, hotel.kitchen, "500")
    memo = await draft_purchase(hotel, "120")
    sent = await send(hotel, memo)
    assert sent is not None and sent.state is State.PENDING
    assert sent.memo_number == "СЗ-2027/14" and sent.over_limit_by is None

    first = await finish(hotel, memo, outcome)
    again = await finish(hotel, memo, outcome)

    assert first is not None and first.state is state
    assert again == first


async def test_late_outcome_does_not_break_memo_and_changes_nothing(hotel: Hotel) -> None:
    memo = await draft_purchase(hotel, "120")
    await send(hotel, memo)
    approved = await finish(hotel, memo, Outcome.APPROVED)

    late = await finish(hotel, memo, Outcome.NOT_APPROVED)

    assert late == approved


async def test_withdrawn_draft_is_released_and_other_memos_are_ignored(hotel: Hotel) -> None:
    memo = await draft_purchase(hotel, "120")
    released = await finish(hotel, memo, Outcome.NOT_APPROVED)
    assert released is not None and released.state is State.RELEASED
    assert await finish(hotel, uuid.uuid4(), Outcome.APPROVED) is None
    assert await send(hotel, uuid.uuid4()) is None


async def test_send_needs_a_signer_and_repeat_send_changes_nothing(hotel: Hotel) -> None:
    memo = await draft_purchase(hotel, "120")
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            with pytest.raises(AppError) as error:
                await budgets_api.reserve_on_send(
                    session, memo, memo_number="СЗ-2027/1", signer_ids=[]
                )
    assert error.value.status_code == 422

    first = await send(hotel, memo)
    assert await send(hotel, memo) == first
    await finish(hotel, memo, Outcome.NOT_APPROVED)
    assert await _code(send(hotel, memo)) == budgets_api.ERR_BUDGET_WRONG_STATE


async def test_overrun_with_controller_mode_needs_a_controller_signer(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, overrun="controller")
    await set_limit(hotel, hotel.kitchen, "100")
    memo = await draft_purchase(hotel, "150")

    refused = await _code(send(hotel, memo, hotel.manager))
    signed = await send(hotel, memo, hotel.manager, hotel.controller)

    assert refused == budgets_api.ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER
    assert signed is not None and signed.over_limit_by == Decimal("50.00")


async def test_controller_does_not_sign_overrun_of_own_purchase(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, overrun="controller")
    with tenant_context(hotel.tenant_id):
        await budgets_api.set_department_owners(
            hotel.controller, hotel.kitchen, [hotel.owner.user_id, hotel.controller.user_id]
        )
    memo = await draft_purchase(hotel, "150", author=hotel.controller)

    assert await _code(send(hotel, memo, hotel.controller)) == (
        budgets_api.ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER
    )
    assert await send(hotel, memo, hotel.second_controller) is not None


async def test_warn_mode_sends_overrun_and_marks_it(hotel: Hotel) -> None:
    memo = await draft_purchase(hotel, "150")
    sent = await send(hotel, memo)
    assert sent is not None and sent.over_limit_by == Decimal("150.00")


async def test_two_sends_on_one_limit_second_sees_first(hotel: Hotel) -> None:
    """Принудительное чередование: первая отправка заняла сумму и держит транзакцию, вторая
    стартует и ждёт блокировку подразделения, а не считает «свободно» без первой."""
    await set_limit(hotel, hotel.kitchen, "100")
    first_memo = await draft_purchase(hotel, "70")
    second_memo = await draft_purchase(hotel, "70")
    reserved = asyncio.Event()
    second_started = asyncio.Event()

    async def first() -> budgets_api.PurchaseRead | None:
        with tenant_context(hotel.tenant_id):
            async with session_scope() as session:
                result = await budgets_api.reserve_on_send(
                    session, first_memo, memo_number="СЗ-2027/1", signer_ids=[uuid.uuid4()]
                )
                reserved.set()
                await asyncio.wait_for(second_started.wait(), timeout=5)
                await asyncio.sleep(0.3)  # вторая успевает упереться в блокировку
                return result

    async def second() -> budgets_api.PurchaseRead | None:
        await asyncio.wait_for(reserved.wait(), timeout=5)
        second_started.set()
        return await send(hotel, second_memo)

    one, two = await asyncio.gather(first(), second())

    assert one is not None and one.over_limit_by is None
    assert two is not None and two.over_limit_by == Decimal("40.00")
    assert (await numbers(hotel, hotel.kitchen)).free == Decimal("-40.00")


async def test_completed_purchase_stays_spent(hotel: Hotel) -> None:
    """Оплат из учёта ещё нет: «Закупка завершена» — слово человека, что она оплачена.
    Потраченное не возвращается в «Свободно»."""
    await set_limit(hotel, hotel.kitchen, "500")
    memo = await draft_purchase(hotel, "200")
    sent = await send(hotel, memo)
    assert sent is not None
    with tenant_context(hotel.tenant_id):
        assert await _code(budgets_api.complete_purchase(hotel.owner, sent.id)) == (
            budgets_api.ERR_BUDGET_WRONG_STATE
        )
    await finish(hotel, memo, Outcome.APPROVED)

    with tenant_context(hotel.tenant_id):
        assert await _code(budgets_api.complete_purchase(hotel.other_owner, sent.id)) == (
            budgets_api.ERR_BUDGET_NOT_FOUND
        )
        assert await _code(budgets_api.complete_purchase(hotel.viewer, sent.id)) == (
            budgets_api.ERR_BUDGET_NOT_FOUND
        )
        closed = await budgets_api.complete_purchase(hotel.controller, sent.id)

    assert closed.state is State.CLOSED
    after = await numbers(hotel, hotel.kitchen)
    assert (after.committed, after.paid) == (Decimal("0.00"), Decimal("200.00"))
    assert after.free == Decimal("300.00") and after.spent_percent == 40
    # И следующая закупка видит её: 400 при свободных 300 — превышение.
    second = await send(hotel, await draft_purchase(hotel, "400"))
    assert second is not None and second.over_limit_by == Decimal("100.00")


async def test_only_owner_of_active_department_drafts_and_edits(hotel: Hotel) -> None:
    for staff in (hotel.other_owner, hotel.controller, hotel.manager):
        with pytest.raises(AppError) as error:
            await draft_purchase(hotel, "10", author=staff)
        assert error.value.code == budgets_api.ERR_BUDGET_NOT_FOUND

    memo = await draft_purchase(hotel, "10")
    edit = budgets_api.PurchaseInput(
        department_id=hotel.kitchen, amount=Decimal("25"), description="Скатерти"
    )
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            edited = await budgets_api.update_purchase(session, hotel.owner, memo, edit)
        async with session_scope() as session:
            with pytest.raises(AppError) as foreign:
                await budgets_api.update_purchase(session, hotel.other_owner, memo, edit)
    assert edited.amount == Decimal("25.00") and edited.description == "Скатерти"
    assert foreign.value.code == budgets_api.ERR_BUDGET_NOT_FOUND

    await send(hotel, memo)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            with pytest.raises(AppError) as late:
                await budgets_api.update_purchase(session, hotel.owner, memo, edit)
    assert late.value.code == budgets_api.ERR_BUDGET_WRONG_STATE


async def test_inactive_department_and_article_are_refused(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        article = await budgets_api.create_article(
            hotel.controller, budgets_api.NameInput(name="Текстиль")
        )
        await budgets_api.update_article(
            hotel.controller, article.id, budgets_api.NameInput(name="Текстиль"), is_active=False
        )
    with pytest.raises(AppError) as old_article:
        await draft_purchase(hotel, "10", article_id=article.id)
    assert old_article.value.code == budgets_api.ERR_BUDGET_NOT_FOUND

    memo = await draft_purchase(hotel, "10")
    with tenant_context(hotel.tenant_id):
        await budgets_api.update_department(
            hotel.controller, hotel.kitchen, budgets_api.NameInput(name="Кухня"), is_active=False
        )
    assert await _code(send(hotel, memo)) == budgets_api.ERR_BUDGET_WRONG_STATE
    with pytest.raises(AppError) as closed_department:
        await draft_purchase(hotel, "10")
    assert closed_department.value.code == budgets_api.ERR_BUDGET_WRONG_STATE


async def test_purchase_list_hides_foreign_departments_and_drafts(hotel: Hotel) -> None:
    sent_memo = await draft_purchase(hotel, "10")
    await send(hotel, sent_memo)
    await draft_purchase(hotel, "20")

    with tenant_context(hotel.tenant_id):
        own = await budgets_api.list_purchases(hotel.owner)
        viewer = await budgets_api.list_purchases(hotel.viewer)
        foreign = await budgets_api.list_purchases(hotel.other_owner)

    assert sorted(row.amount for row in own) == [Decimal("10.00"), Decimal("20.00")]
    assert [row.amount for row in viewer] == [Decimal("10.00")]
    assert foreign == []


async def test_purchase_card_follows_the_list_rules(hotel: Hotel) -> None:
    sent_memo = await draft_purchase(hotel, "10")
    await send(hotel, sent_memo)
    await draft_purchase(hotel, "20")

    with tenant_context(hotel.tenant_id):
        kitchen = await budgets_api.list_purchases(hotel.owner, department_id=hotel.kitchen)
        ids = {row.amount: row.id for row in kitchen}
        sent_id, draft_id = ids[Decimal("10.00")], ids[Decimal("20.00")]

        assert (await budgets_api.get_purchase(hotel.viewer, sent_id)).id == sent_id
        own_draft = await budgets_api.get_purchase(hotel.owner, draft_id)
        assert own_draft.state is budgets_api.PurchaseState.DRAFT
        hidden = (
            (hotel.controller, draft_id),
            (hotel.other_owner, sent_id),
            (hotel.manager, sent_id),
            (hotel.controller, uuid.uuid4()),
        )
        for staff, purchase_id in hidden:
            with pytest.raises(AppError) as refused:
                await budgets_api.get_purchase(staff, purchase_id)
            assert refused.value.code == budgets_api.ERR_BUDGET_NOT_FOUND
        with pytest.raises(AppError) as foreign:
            await budgets_api.list_purchases(hotel.other_owner, department_id=hotel.kitchen)
        assert foreign.value.code == budgets_api.ERR_BUDGET_NOT_FOUND
