"""Закупка глазами своей записки (spec 0093 §4, §8, §11, PR 3): сохранение полей формы,
распорядитель к моменту отправки, копия «на основе», полоса подписанту и сверка воркера."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.tests.conftest import (
    MAY,
    Hotel,
    configure,
    draft_purchase,
    finish,
    new_memo,
    numbers,
    send,
    set_limit,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Outcome = budgets_api.MemoOutcome
State = budgets_api.PurchaseState


async def _strip(
    hotel: Hotel, memo_id: uuid.UUID, *, as_signer: bool = True
) -> budgets_api.PurchaseBudget | None:
    with tenant_context(hotel.tenant_id):
        return await budgets_api.purchase_budget(hotel.manager, memo_id, as_signer=as_signer)


async def test_save_creates_then_edits_the_same_purchase(hotel: Hotel) -> None:
    memo = await new_memo(hotel, hotel.owner)
    with tenant_context(hotel.tenant_id):
        for amount in ("10", "25"):
            async with session_scope() as session:
                await budgets_api.save_purchase(
                    session,
                    hotel.owner,
                    memo,
                    budgets_api.PurchaseInput(
                        department_id=hotel.kitchen, amount=Decimal(amount), description="Скатерти"
                    ),
                )
        [row] = await budgets_api.list_purchases(hotel.owner)
        own = await budgets_api.own_purchase(hotel.owner, memo)
        foreign = await budgets_api.own_purchase(hotel.other_owner, memo)
    assert row.amount == Decimal("25.00") and foreign is None
    assert own is not None and dict(own) == row.model_dump(exclude={"paid"})


async def test_removed_owner_does_not_send_his_draft(hotel: Hotel) -> None:
    memo = await draft_purchase(hotel, "120")
    with tenant_context(hotel.tenant_id):
        await budgets_api.set_department_owners(
            hotel.controller, hotel.kitchen, [hotel.other_owner.user_id]
        )
    with pytest.raises(AppError) as refused:
        await send(hotel, memo)
    assert refused.value.code == budgets_api.ERR_BUDGET_NOT_FOUND
    assert "не распорядитель" in str(refused.value)
    assert (await numbers(hotel, hotel.kitchen)).committed == Decimal("0.00")


async def test_draft_withdrawn_before_sending_is_nobodys_business(hotel: Hotel) -> None:
    draft, sent = [await draft_purchase(hotel, amount) for amount in ("10", "20")]
    await send(hotel, sent)
    for memo in (draft, sent):
        await finish(hotel, memo, Outcome.NOT_APPROVED)
    with tenant_context(hotel.tenant_id):
        for staff in (hotel.owner, hotel.controller, hotel.viewer):
            [row] = await budgets_api.list_purchases(staff)
            assert row.amount == Decimal("20.00") and row.state is State.RELEASED


async def test_copy_takes_fields_and_drops_what_is_gone(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        article = await budgets_api.create_article(
            hotel.controller, budgets_api.NameInput(name="Текстиль")
        )
    source = await draft_purchase(hotel, "120", article_id=article.id)
    await send(hotel, source)
    await finish(hotel, source, Outcome.NOT_APPROVED)

    async def copied() -> budgets_api.PurchaseRead | None:
        memo = await new_memo(hotel, hotel.owner)
        with tenant_context(hotel.tenant_id):
            async with session_scope() as session:
                return await budgets_api.copy_purchase(session, hotel.owner, source, memo)

    first = await copied()
    assert first is not None and first.state is State.DRAFT and first.period_start is None
    assert (first.amount, first.article_id) == (Decimal("120.00"), article.id)
    assert first.description == "Банные полотенца" and first.memo_number is None

    with tenant_context(hotel.tenant_id):
        await budgets_api.update_article(
            hotel.controller, article.id, budgets_api.NameInput(name="Текстиль"), is_active=False
        )
    without_article = await copied()
    assert without_article is not None and without_article.article_id is None

    with tenant_context(hotel.tenant_id):
        await budgets_api.set_department_owners(
            hotel.controller, hotel.kitchen, [hotel.other_owner.user_id]
        )
    assert await copied() is None


async def test_strip_counts_others_and_what_is_left(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    other = await draft_purchase(hotel, "30")
    await send(hotel, other)
    memo = await draft_purchase(hotel, "90")
    assert await _strip(hotel, memo) is None  # черновик: периода ещё нет

    await send(hotel, memo)
    strip = await _strip(hotel, memo)
    assert strip is not None and strip.department_name == "Кухня" and strip.period_start == MAY
    assert (strip.limit, strip.committed, strip.amount, strip.free) == (
        Decimal("100.00"),
        Decimal("30.00"),
        Decimal("90.00"),
        Decimal("-20.00"),
    )
    # Числа живые: лимит подняли — превышения больше нет.
    await set_limit(hotel, hotel.kitchen, "50")
    raised = await _strip(hotel, memo)
    assert raised is not None and raised.free == Decimal("30.00")
    # Не подписант без прав на бюджеты полосы не видит, уровень manager их не даёт.
    assert await _strip(hotel, memo, as_signer=False) is None
    assert await _strip(hotel, uuid.uuid4()) is None


async def test_strip_keeps_the_period_of_the_purchase(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, carry_over=False)
    await set_limit(hotel, hotel.kitchen, "100")
    memo = await draft_purchase(hotel, "40")
    await send(hotel, memo)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE purchases SET period_start = '2027-04-01' WHERE memo_id = :memo"),
                {"memo": memo},
            )
    strip = await _strip(hotel, memo)
    # Апрельская закупка в мае: лимит мая к ней не относится.
    assert strip is not None and (strip.limit, strip.free) == (Decimal("0.00"), Decimal("-40.00"))


async def test_settle_moves_only_what_is_stuck(hotel: Hotel) -> None:
    released, approved, done = [await draft_purchase(hotel, "10") for _ in range(3)]
    for memo in (released, approved, done):
        await send(hotel, memo)
    await finish(hotel, done, Outcome.APPROVED)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            opened = {row.memo_id for row in await budgets_api.open_purchases(session)}
            assert opened == {released, approved}
            assert await budgets_api.settle_purchase(session, released, Outcome.NOT_APPROVED)
            assert await budgets_api.settle_purchase(session, approved, Outcome.APPROVED)
            assert not await budgets_api.settle_purchase(session, done, Outcome.APPROVED)
            assert not await budgets_api.settle_purchase(session, released, Outcome.NOT_APPROVED)
            assert not await budgets_api.settle_purchase(session, uuid.uuid4(), Outcome.APPROVED)
            assert await budgets_api.open_purchases(session) == []
    assert (await numbers(hotel, hotel.kitchen)).committed == Decimal("20.00")


async def test_settle_waits_for_a_running_step_and_finds_nothing_to_fix(hotel: Hotel) -> None:
    """Принудительное чередование: подпись перевела закупку, но ещё не закоммичена; сверка
    ждёт её блокировку и видит уже одобренную, а не освобождает сумму."""
    memo = await draft_purchase(hotel, "10")
    await send(hotel, memo)
    moved, checking = asyncio.Event(), asyncio.Event()

    async def signature() -> None:
        with tenant_context(hotel.tenant_id):
            async with session_scope() as session:
                await budgets_api.on_memo_status(session, memo, Outcome.APPROVED)
                moved.set()
                await asyncio.wait_for(checking.wait(), timeout=5)
                await asyncio.sleep(0.3)  # сверка успевает упереться в блокировку

    async def check() -> bool:
        await asyncio.wait_for(moved.wait(), timeout=5)
        checking.set()
        with tenant_context(hotel.tenant_id):
            async with session_scope() as session:
                return await budgets_api.settle_purchase(session, memo, Outcome.NOT_APPROVED)

    _, fixed = await asyncio.gather(signature(), check())
    assert fixed is False
    with tenant_context(hotel.tenant_id):
        [row] = await budgets_api.list_purchases(hotel.owner)
    assert row.state is State.APPROVED


async def test_orphans_are_released_and_approved_ones_kept(hotel: Hotel) -> None:
    pending, draft, approved = [await draft_purchase(hotel, "10") for _ in range(3)]
    await send(hotel, pending)
    await send(hotel, approved)
    await finish(hotel, approved, Outcome.APPROVED)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(text("DELETE FROM memos"))  # срок хранения записок
        async with session_scope() as session:
            assert await budgets_api.release_orphans(session) == 2
            assert await budgets_api.release_orphans(session) == 0
        states = [row.state for row in await budgets_api.list_purchases(hotel.owner)]
    # Черновика, который так и не отправили, в списке нет: «Не одобрена» о нём — неправда.
    assert sorted(states) == [State.APPROVED, State.RELEASED]
    assert (await numbers(hotel, hotel.kitchen)).committed == Decimal("10.00")
