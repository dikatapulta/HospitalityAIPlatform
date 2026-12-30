"""Кто видит записку, снятую с исполнения (spec 0117 §8, #1927): обычное «Снять с исполнения»
уводит её у коллег по шагу, даже если снял автор, сам стоящий на шаге; снятую вместе с мероприятием
банкета шаг, где она ждала, видит и дальше."""

from __future__ import annotations

import uuid

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import banquet, payment, payout
from hospitality.modules.memos.tests.conftest import Hotel
from hospitality.modules.memos.tests.payment import card, mark, refusal
from hospitality.platform.memo_routes_config import ExecutionChains
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError

GONE = (memos_api.ERR_MEMO_NOT_FOUND, "")
State = memos_api.ExecutionState


async def _sees(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> bool:
    """Карточка ему открывается; нет — тот же отказ, что у чужой записки."""
    try:
        await card(hotel, staff, memo_id)
    except AppError:
        assert await refusal(hotel, memos_api.get_memo(staff, memo_id)) == GONE
        return False
    return True


async def test_money_memo_taken_off_by_its_author_on_the_step(hotel: Hotel) -> None:
    """Кассир написал денежную записку и снял её сам: коллега по кассе и поставленный туда позже
    её не видят, автор — видит."""
    cashiers = (hotel.author, hotel.outsider)
    await payment.set_up(hotel, memo_execution_chains=payment.chains(hotel, cashiers=cashiers))
    memo_id = await payment.approved(hotel)
    assert await _sees(hotel, hotel.outsider, memo_id)
    off = memos_api.CancelIntent(step_key="kassa", reason="Купили дешевле")
    assert (await mark(hotel, hotel.author, memo_id, off)).state is State.CANCELLED
    later = payment.chains(hotel, cashiers=(*cashiers, hotel.signer_a))
    await payment.set_up(hotel, memo_execution_chains=later)
    assert not await _sees(hotel, hotel.outsider, memo_id)
    assert not await _sees(hotel, hotel.signer_a, memo_id)
    assert await _sees(hotel, hotel.author, memo_id)


async def test_payout_taken_off_by_its_author_on_the_step(hotel: Hotel) -> None:
    """Автор выплаты сам начисляет: снял её — бухгалтер расчётов рядом с ним её больше не видит."""
    accrual = payout.payroll(hotel)[0].model_copy(
        update={"people_ids": payment.ids(hotel.author, hotel.signer_b)}
    )
    chains = ExecutionChains(payroll=(accrual, payout.payroll(hotel)[1]))
    await payout.set_up(hotel, memo_execution_chains=chains)
    memo_id = await payout.approved(hotel)
    assert await _sees(hotel, hotel.signer_b, memo_id)
    off = memos_api.CancelIntent(step_key="accrual", reason="Выход не состоялся")
    assert (await mark(hotel, hotel.author, memo_id, off)).state is State.CANCELLED
    assert not await _sees(hotel, hotel.signer_b, memo_id)
    assert not await _sees(hotel, hotel.outsider, memo_id)
    assert await _sees(hotel, hotel.author, memo_id)


async def test_banquet_memo_taken_off_with_the_event_stays_with_its_step(hotel: Hotel) -> None:
    """«Отменить мероприятие»: записку, ждавшую начисления, бухгалтер расчётов видит и дальше —
    платить не надо; кассе следующего шага и чужому её не видно."""
    await banquet.set_up(hotel)
    memos = await banquet.approved(hotel)
    service_id = memos[banquet.SERVICE]
    await banquet.close(hotel, service_id, banquet.CANCEL)
    shown = await card(hotel, hotel.signer_b, service_id)
    assert shown.banquet_closed is not None
    assert shown.execution is not None and shown.execution.state is State.CANCELLED
    assert not await _sees(hotel, hotel.outsider, service_id)
    assert not await _sees(hotel, hotel.senior, service_id)
