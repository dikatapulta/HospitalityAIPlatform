"""Страховка пары «закупка ↔ записка» (spec 0093 §4, §11): проход воркера доводит закупку,
мимо которой прошёл исход записки, не трогает идущие и не спорит с действием, начатым во время
прохода; сбой одного отеля остальных не держит."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy import text
from structlog.testing import capture_logs

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.memos import api as memos_api
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import budgets_purchase_sweep
from hospitality.staff_portal.budgets_purchase_sweep import settle_purchases
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_budgets_purchases import (
    Desk,
    app,
    begin,
    complete,
    drafted,
    make_desk,
    purchase_of,
    shared_redis,
    stand,
)
from hospitality.worker import run_worker

__all__ = ["app", "shared_redis", "stand"]

State = budgets_api.PurchaseState


def _settled(desk: Desk, outcome: str) -> float:
    labels = {"tenant_id": str(desk.tenant_id), "outcome": outcome}
    return REGISTRY.get_sample_value("budget_purchases_settled_total", labels) or 0.0


async def _sent(client: AsyncClient, desk: Desk) -> str:
    memo = await drafted(client, desk, "10")
    assert (await complete(client, memo, await begin(client, memo, {"kind": "send"}))).is_success
    return memo


async def _memo_status(desk: Desk, memo: str, status: memos_api.MemoStatus) -> None:
    """Исход мимо кабинета: статус записки сменился, а закупку никто не позвал."""
    with tenant_context(desk.tenant_id):
        async with session_scope() as session:
            await session.execute(
                text("UPDATE memos SET status = :status WHERE id = :id"),
                {"status": status.value, "id": uuid.UUID(memo)},
            )


async def test_pass_settles_missed_outcomes_once(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author = stand["author"]
    rejected, approved, waiting = [await _sent(author, desk) for _ in range(3)]
    withdrawn_draft = await drafted(author, desk, "10")
    await _memo_status(desk, rejected, memos_api.MemoStatus.REJECTED)
    await _memo_status(desk, approved, memos_api.MemoStatus.APPROVED)
    await _memo_status(desk, withdrawn_draft, memos_api.MemoStatus.WITHDRAWN)

    with capture_logs() as logs:
        assert await settle_purchases() == 3
        assert await settle_purchases() == 0

    states = {memo: (await purchase_of(desk, memo)).state for memo in (rejected, approved, waiting)}
    assert states == {
        rejected: State.RELEASED,
        approved: State.APPROVED,  # деньги обещаны — одобренную сверка не освобождает
        waiting: State.PENDING,
    }
    assert (await purchase_of(desk, withdrawn_draft)).state is State.RELEASED
    assert (_settled(desk, "not_approved"), _settled(desk, "approved")) == (2.0, 1.0)
    warned = [log for log in logs if log["event"] == "budgets.purchase_out_of_sync"]
    assert len(warned) == 3 and all(log["log_level"] == "warning" for log in warned)


async def test_pass_frees_a_purchase_whose_memo_is_gone(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    memo = await _sent(stand["author"], desk)
    with tenant_context(desk.tenant_id):
        async with session_scope() as session:
            await session.execute(text("DELETE FROM memos WHERE id = :id"), {"id": uuid.UUID(memo)})
    assert await settle_purchases() == 1
    with tenant_context(desk.tenant_id):
        [row] = await budgets_api.list_purchases(desk.controller)
    assert row.state is State.RELEASED and row.memo_id is None
    assert _settled(desk, "memo_deleted") == 1.0


async def test_signature_between_the_two_looks_leaves_nothing_to_settle(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Принудительное чередование: проход прочитал закупку «на подписи», затем последняя
    подпись закоммитилась, и статус записки проход читает уже новым — кажется, что разошлись.
    Второй взгляд, под блокировкой, видит одобренную закупку: чинить и считать нечего."""
    desk = await make_desk(stand, portal_hotel)
    memo = await _sent(stand["author"], desk)
    signature = await begin(stand["signer"], memo, {"kind": "sign"})
    real = budgets_api.open_purchases

    async def then_signed(*args: Any) -> list[budgets_api.OpenPurchase]:
        opened = await real(*args)
        if opened:
            assert (await complete(stand["signer"], memo, signature)).is_success
        return opened

    monkeypatch.setattr(budgets_api, "open_purchases", then_signed)
    with capture_logs() as logs:
        assert await settle_purchases() == 0
    assert (await purchase_of(desk, memo)).state is State.APPROVED
    assert _settled(desk, "approved") == 0.0
    assert not [log for log in logs if log["event"] == "budgets.purchase_out_of_sync"]


async def test_broken_hotel_is_logged_and_worker_goes_on(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = await make_desk(stand, portal_hotel)

    async def broken(*args: object) -> list[budgets_api.OpenPurchase]:
        raise RuntimeError("db is down")

    monkeypatch.setattr(budgets_api, "open_purchases", broken)
    with capture_logs() as logs:
        assert await settle_purchases() == 0
    [failed] = [log for log in logs if log.get("tenant_id") == str(desk.tenant_id)]
    assert failed["error_code"] == budgets_api.ERR_BUDGET_PAIR_CHECK_FAILED

    calls = 0

    async def broken_pass() -> int:
        nonlocal calls
        calls += 1
        raise RuntimeError("db is down")

    async def empty_delivery(*args: object, **kwargs: object) -> int:
        return 0

    monkeypatch.setattr("hospitality.worker.settle_purchases", broken_pass)
    monkeypatch.setattr("hospitality.worker.deliver_pending_events", empty_delivery)
    monkeypatch.setenv("WORKER_STAY_AUTO_CHECKOUT_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "1e-6")
    get_settings.cache_clear()
    try:
        await run_worker(iterations=2)  # не бросает — цикл воркера сверка не роняет
    finally:
        get_settings.cache_clear()
    assert calls == 2
    assert budgets_purchase_sweep.settle_purchases is settle_purchases
