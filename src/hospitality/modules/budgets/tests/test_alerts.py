"""Пороги и превышение (spec 0093 §5, §11 «Пороги»): одно предупреждение на порог за период,
кого зовут, что в тексте нет сумм, и что два события разом порог не проскочат."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.budgets import alerts
from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.models import BudgetAlert
from hospitality.modules.budgets.tests.conftest import (
    MAY,
    NOW,
    Hotel,
    configure,
    draft_purchase,
    finish,
    make_hotel,
    send,
    set_limit,
)
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context


async def _due(hotel: Hotel) -> list[budgets_api.BudgetPush]:
    with tenant_context(hotel.tenant_id):
        return await budgets_api.pushes_due()


async def _announce(hotel: Hotel) -> list[budgets_api.BudgetPush]:
    """Что позвали бы сейчас — и отметить, как это делает рассылка."""
    pushes = await _due(hotel)
    with tenant_context(hotel.tenant_id):
        await budgets_api.mark_pushed(pushes)
    return pushes


async def _thresholds(hotel: Hotel) -> list[tuple[date, int]]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                select(BudgetAlert.period_start, BudgetAlert.threshold).order_by(
                    BudgetAlert.period_start, BudgetAlert.threshold
                )
            )
            return [(period, threshold) for period, threshold in rows]


@contextmanager
def _clock_at(moment: datetime) -> Iterator[None]:
    """Другое «сейчас» — своим контекстом: общий `monkeypatch` снимается позже `frozen_now` и
    вернул бы замороженное время остальным тестам прогона."""
    with pytest.MonkeyPatch.context() as patch:
        for module in ("alerts", "periods", "purchases"):
            patch.setattr(f"hospitality.modules.budgets.{module}.utc_now", lambda: moment)
        yield


async def test_threshold_calls_owners_and_controllers_once_a_period(
    hotel: Hotel,
) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await send(hotel, await draft_purchase(hotel, "790"))
    assert await _due(hotel) == []  # 79 %

    await send(hotel, await draft_purchase(hotel, "10"))
    [push] = await _announce(hotel)

    assert push.body == alerts.PUSH_NEAR_END
    assert push.department_id == hotel.kitchen
    assert push.user_ids == {
        hotel.owner.user_id,
        hotel.controller.user_id,
        hotel.second_controller.user_id,
    }
    # Дальше по тому же порогу — тихо: и новая закупка, и отказ с повторным проходом порога.
    extra = await draft_purchase(hotel, "50")
    await send(hotel, extra)
    await finish(hotel, extra, budgets_api.MemoOutcome.NOT_APPROVED)
    await send(hotel, await draft_purchase(hotel, "50"))
    assert await _due(hotel) == []
    assert await _thresholds(hotel) == [(MAY, 80)]

    # Новый период — порог звучит заново, при первом же событии.
    with _clock_at(datetime(2027, 6, 2, 7, 0, tzinfo=UTC)):
        await send(hotel, await draft_purchase(hotel, "1"))
        assert [push.body for push in await _announce(hotel)] == [alerts.PUSH_NEAR_END]
    assert await _thresholds(hotel) == [(MAY, 80), (date(2027, 6, 1), 80)]


async def test_jump_over_two_thresholds_calls_once_with_the_highest(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "100"))

    [push] = await _announce(hotel)

    assert push.body == alerts.PUSH_EXHAUSTED
    assert await _thresholds(hotel) == [(MAY, 80), (MAY, 100)]
    assert await _due(hotel) == []


async def test_limit_lowered_or_moved_away_crosses_the_threshold(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await send(hotel, await draft_purchase(hotel, "400"))
    await set_limit(hotel, hotel.kitchen, "-500")  # 400 из 500 — 80 %
    assert [push.body for push in await _announce(hotel)] == [alerts.PUSH_NEAR_END]

    with tenant_context(hotel.tenant_id):
        await budgets_api.transfer(
            hotel.controller,
            budgets_api.TransferInput(
                from_department_id=hotel.kitchen,
                to_department_id=hotel.housekeeping,
                period=MAY,
                amount=Decimal("500"),
                reason="Ремонт",
            ),
        )
    # Лимита не осталось, а деньги заняты: процента нет, но лимит исчерпан.
    [push] = await _announce(hotel)
    assert (push.department_id, push.body) == (hotel.kitchen, alerts.PUSH_EXHAUSTED)


async def test_department_without_a_limit_crosses_nothing(hotel: Hotel) -> None:
    await send(hotel, await draft_purchase(hotel, "10"))

    assert await _thresholds(hotel) == []
    # О самой закупке контролёры узнают: она вся сверх лимита.
    assert [push.body for push in await _announce(hotel)] == [alerts.PUSH_OVERRUN]


async def test_overrun_calls_controllers_but_not_its_author(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await budgets_api.set_department_owners(
            hotel.controller, hotel.kitchen, [hotel.owner.user_id, hotel.controller.user_id]
        )
    memo = await draft_purchase(hotel, "10", author=hotel.controller)
    sent = await send(hotel, memo)
    assert sent is not None

    [push] = await _due(hotel)
    assert push.purchase_id == sent.id
    assert push.user_ids == {hotel.second_controller.user_id}

    # Записку отозвали раньше, чем дошла рассылка: решать больше нечего.
    await finish(hotel, memo, budgets_api.MemoOutcome.NOT_APPROVED)
    assert await _due(hotel) == []


async def test_texts_carry_no_sums_and_no_names(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "555"))

    pushes = await _due(hotel)

    assert {push.body for push in pushes} == {alerts.PUSH_EXHAUSTED, alerts.PUSH_OVERRUN}
    for push in pushes:
        assert not re.search(r"\d", push.body)
        assert "Кухня" not in push.body and "полотенца" not in push.body


async def test_section_off_and_stale_thresholds_stay_silent(
    hotel: Hotel,
) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "85"))
    off = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        memos_enabled=True,
        budgets_enabled=False,
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, hotel.tenant_id, off)
    assert await _due(hotel) == []

    await configure(hotel.tenant_id)
    assert len(await _due(hotel)) == 1
    with _clock_at(NOW + timedelta(days=2)):
        assert await _due(hotel) == []


async def test_hotels_do_not_hear_each_other(hotel: Hotel) -> None:
    other = await make_hotel("hotel-budgets-two")
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "85"))

    assert await _due(other) == []
    assert len(await _due(hotel)) == 1


async def test_send_during_limit_change_does_not_slip_past_the_threshold(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Лимит урезают с 1000 до 500 и держат транзакцию, пока отправляют закупку на 450: по
    отдельности — 0 и 45 %, вместе — 90 %. Без общей блокировки порог не заметил бы никто."""
    await set_limit(hotel, hotel.kitchen, "1000")
    memo = await draft_purchase(hotel, "450")
    inside, rival = asyncio.Event(), asyncio.Event()
    real = alerts.record_crossed

    async def held(*args: Any) -> None:
        await real(*args)
        inside.set()
        await asyncio.wait_for(rival.wait(), timeout=10)
        await asyncio.sleep(0.3)  # соперник успевает упереться в блокировку

    monkeypatch.setattr("hospitality.modules.budgets.allocations.record_crossed", held)

    async def follow() -> budgets_api.PurchaseRead | None:
        await asyncio.wait_for(inside.wait(), timeout=10)
        rival.set()
        return await send(hotel, memo)

    await asyncio.gather(set_limit(hotel, hotel.kitchen, "-500"), follow())

    assert await _thresholds(hotel) == [(MAY, 80)]


async def test_opposite_transfers_do_not_deadlock(hotel: Hotel) -> None:
    await set_limit(hotel, hotel.kitchen, "1000")
    await set_limit(hotel, hotel.housekeeping, "1000")

    async def move(source: uuid.UUID, target: uuid.UUID) -> None:
        with tenant_context(hotel.tenant_id):
            await budgets_api.transfer(
                hotel.controller,
                budgets_api.TransferInput(
                    from_department_id=source,
                    to_department_id=target,
                    period=MAY,
                    amount=Decimal("10"),
                    reason="Навстречу",
                ),
            )

    pair = (hotel.kitchen, hotel.housekeeping)
    await asyncio.gather(*(move(*pair) for _ in range(4)), *(move(*pair[::-1]) for _ in range(4)))
