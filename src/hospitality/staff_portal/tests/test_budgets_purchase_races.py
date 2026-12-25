"""Гонки закупки с принудительным чередованием (spec 0093 §4, §11; PR 3 серии #1317).

Первое действие доходит до бюджета и держит транзакцию открытой, пока второе не стартует и
не упрётся в блокировку; только потом первое заканчивается. Так проверяется порядок, а не
везение: без блокировок второе прочитало бы прежнее.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.memos import api as memos_api
from hospitality.platform.budget_config import BudgetOverrun
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_budgets_purchases import (
    API,
    app,
    begin,
    complete,
    drafted,
    fields,
    make_desk,
    member_fields,
    numbers,
    post,
    purchase_of,
    refusal,
    shared_redis,
    stand,
)
from hospitality.staff_portal.tests.test_memos_screens import API as MEMO_API
from hospitality.staff_portal.tests.test_memos_screens import MEMOS

__all__ = ["app", "shared_redis", "stand"]

State = budgets_api.PurchaseState


class Hold:
    """Первый вызов функции бюджета выполняется и держит транзакцию до старта соперника."""

    def __init__(self, patch: pytest.MonkeyPatch, name: str) -> None:
        self.inside = asyncio.Event()
        self.rival = asyncio.Event()
        self._real: Callable[..., Awaitable[Any]] = getattr(budgets_api, name)
        patch.setattr(budgets_api, name, self._call)

    async def _call(self, *args: Any, **kwargs: Any) -> Any:
        result = await self._real(*args, **kwargs)
        if not self.inside.is_set():
            self.inside.set()
            await asyncio.wait_for(self.rival.wait(), timeout=10)
            await asyncio.sleep(0.3)  # соперник успевает упереться в блокировку
        return result

    async def race[A, B](self, first: Awaitable[A], second: Awaitable[B]) -> tuple[A, B]:
        async def follow() -> B:
            await asyncio.wait_for(self.inside.wait(), timeout=10)
            self.rival.set()
            return await second

        return await asyncio.gather(first, follow())


async def test_two_purchases_on_one_limit_second_sees_first(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = await make_desk(stand, portal_hotel, limit="100")
    author = stand["author"]
    memos = [await drafted(author, desk, "70") for _ in range(2)]
    bodies = [await begin(author, memo, {"kind": "send"}) for memo in memos]
    hold = Hold(monkeypatch, "reserve_on_send")

    answers = await hold.race(
        complete(author, memos[0], bodies[0]), complete(author, memos[1], bodies[1])
    )

    assert [answer.status_code for answer in answers] == [200, 200]
    first, second = [await purchase_of(desk, memo) for memo in memos]
    assert first.over_limit_by is None and second.over_limit_by == Decimal("40.00")
    assert first.memo_number != second.memo_number
    assert (await numbers(desk)).free == Decimal("-40.00")


async def test_second_purchase_is_refused_when_only_a_controller_may_overrun(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Обе по отдельности в лимите, контролёра нет ни в одной: вторая не уходит вовсе — ни
    номера, ни статуса, ни суммы."""
    desk = await make_desk(stand, portal_hotel, limit="100", overrun=BudgetOverrun.CONTROLLER)
    author = stand["author"]
    memos = [await drafted(author, desk, "70") for _ in range(2)]
    bodies = [await begin(author, memo, {"kind": "send"}) for memo in memos]
    hold = Hold(monkeypatch, "reserve_on_send")

    sent, refused = await hold.race(
        complete(author, memos[0], bodies[0]), complete(author, memos[1], bodies[1])
    )

    assert sent.status_code == 200
    assert refusal(refused) == (409, budgets_api.ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER)
    left = await purchase_of(desk, memos[1])
    assert left.state is State.DRAFT and left.memo_number is None
    assert "Черновик" in (await author.get(f"{MEMOS}/{memos[1]}")).text
    assert (await numbers(desk)).committed == Decimal("70.00")


async def test_double_send_of_one_memo_reserves_once(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = await make_desk(stand, portal_hotel, limit="100")
    author = stand["author"]
    memo = await drafted(author, desk, "70")
    bodies = [await begin(author, memo, {"kind": "send"}) for _ in range(2)]
    hold = Hold(monkeypatch, "reserve_on_send")

    sent, repeat = await hold.race(
        complete(author, memo, bodies[0]), complete(author, memo, bodies[1])
    )

    assert sent.status_code == 200
    assert refusal(repeat) == (409, memos_api.ERR_MEMO_WRONG_STATE)
    assert (await numbers(desk)).committed == Decimal("70.00")


async def test_edit_during_send_does_not_change_what_is_signed(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = await make_desk(stand, portal_hotel, limit="100")
    author = stand["author"]
    memo = await drafted(author, desk, "70")
    body = await begin(author, memo, {"kind": "send"})
    hold = Hold(monkeypatch, "reserve_on_send")

    sent, edited = await hold.race(
        complete(author, memo, body),
        post(author, f"{API}/{memo}", fields(desk, "5", desk.signer_id)),
    )

    assert sent.status_code == 200
    assert refusal(edited) == (409, memos_api.ERR_MEMO_WRONG_STATE)
    assert (await purchase_of(desk, memo)).amount == Decimal("70.00")
    assert "Сумма: 70" in (await author.get(f"{MEMOS}/{memo}")).text


async def test_edit_before_send_makes_the_old_confirmation_void(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Правка первой: подтверждали 70, в базе уже 5 — отправка не проходит, сумма не занята."""
    desk = await make_desk(stand, portal_hotel, limit="100")
    author = stand["author"]
    memo = await drafted(author, desk, "70")
    body = await begin(author, memo, {"kind": "send"})
    hold = Hold(monkeypatch, "save_purchase")

    edited, sent = await hold.race(
        post(author, f"{API}/{memo}", fields(desk, "5", desk.signer_id)),
        complete(author, memo, body),
    )

    assert edited.status_code == 200
    assert refusal(sent) == (409, memos_api.ERR_MEMO_WRONG_STATE)
    kept = await purchase_of(desk, memo)
    assert (kept.state, kept.amount) == (State.DRAFT, Decimal("5.00"))
    assert (await numbers(desk)).committed == Decimal("0.00")


@pytest.mark.parametrize("signature_first", [True, False])
async def test_last_signature_against_withdrawal(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    monkeypatch: pytest.MonkeyPatch,
    signature_first: bool,
) -> None:
    """Побеждает первый, и закупка идёт за запиской: подписана — занята, отозвана — свободна."""
    desk = await make_desk(stand, portal_hotel, limit="100")
    author, signer = stand["author"], stand["signer"]
    memo = await drafted(author, desk, "70")
    await complete(author, memo, await begin(author, memo, {"kind": "send"}))
    body = await begin(signer, memo, {"kind": "sign"})
    signature = complete(signer, memo, body)
    withdrawal = post(author, f"{MEMO_API}/{memo}/withdraw", {})
    hold = Hold(monkeypatch, "on_memo_status")

    first, second = await (
        hold.race(signature, withdrawal) if signature_first else hold.race(withdrawal, signature)
    )

    assert first.status_code == 200
    assert refusal(second) == (409, memos_api.ERR_MEMO_WRONG_STATE)
    state = (await purchase_of(desk, memo)).state
    assert state is (State.APPROVED if signature_first else State.RELEASED)
    held = Decimal("70.00") if signature_first else Decimal("0.00")
    assert (await numbers(desk)).committed == held


async def test_owner_removed_before_send_does_not_spend_the_budget(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel, limit="100")
    author = stand["author"]
    memo = await drafted(author, desk, "70")
    body = await begin(author, memo, {"kind": "send"})
    await member_fields(desk.owner.user_id, budget_access=None)
    owners = f"{API.removesuffix('/purchases')}/departments/{desk.kitchen}/owners"
    changed = await post(stand["stranger"], owners, {"owner_ids": [str(desk.signer_id)]})
    assert changed.status_code == 200

    refused = await complete(author, memo, body)

    assert refusal(refused) == (404, budgets_api.ERR_BUDGET_NOT_FOUND)
    assert "не распорядитель" in refused.json()["error"]["message"]
    assert (await numbers(desk)).committed == Decimal("0.00")
    # Править закупку он больше не может — «Изменить» ведёт в карточку, где есть «Отозвать».
    edit = await author.get(f"{MEMOS}/{memo}/edit")
    assert edit.status_code == 303 and edit.headers["location"] == f"{MEMOS}/{memo}"
