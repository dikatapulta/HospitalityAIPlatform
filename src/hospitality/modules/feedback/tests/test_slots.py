"""Места для записи дел и оценок (`slots.py`, #1946): пачка разом проходит целиком и быстро."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback import slots
from hospitality.modules.feedback.tests.complaint_hotel import (
    Cause,
    ComplaintHotel,
    State,
    cards,
    complain,
    make_complaint_hotel,
    set_complaints,
)
from hospitality.modules.feedback.tests.conftest import (
    expect_code,
    feedback_cards,
    guest_request,
)
from hospitality.shared.tenancy import tenant_context

# Больше, чем соединений в пуле приложения (15).
BURST = 20
# Далеко от 30 с ожидания пула и с запасом на медленный CI.
FAST_SECONDS = 10.0
DOWN = feedback_api.FeedbackRating.DOWN


@pytest.fixture
async def hotel(canonical_database: None) -> ComplaintHotel:
    return await make_complaint_hotel()


@asynccontextmanager
async def _fast() -> AsyncIterator[None]:
    started = time.monotonic()
    yield
    assert time.monotonic() - started < FAST_SECONDS


async def test_burst_of_new_complaints_all_get_cards(hotel: ComplaintHotel) -> None:
    async with _fast():
        opened = await asyncio.gather(
            *(complain(hotel, conversation_id=uuid.uuid4()) for _ in range(BURST))
        )

    assert sorted(complaint.number for complaint in opened) == list(range(1, BURST + 1))
    assert all(complaint.card_created for complaint in opened)
    assert {card.id for card in await cards(hotel)} == {c.card_request_id for c in opened}


async def test_burst_of_urgent_messages_in_one_dialog(hotel: ComplaintHotel) -> None:
    """Дописка в срочное дело читает его карточку, не отпуская дело."""
    first = await complain(hotel, cause=Cause.LOSS)

    async with _fast():
        appended = await asyncio.gather(
            *(complain(hotel, text="украли", cause=Cause.LOSS) for _ in range(BURST))
        )

    assert {complaint.id for complaint in appended} == {first.id}
    assert len(await cards(hotel)) == 1


@pytest.mark.parametrize("complaints_on", [True, False])
async def test_burst_of_thumbs_down_and_comments(
    hotel: ComplaintHotel, complaints_on: bool
) -> None:
    """Оценка держит свою транзакцию, пока заводится дело или карточка «Гость недоволен»."""
    await set_complaints(hotel.tenant_id, enabled=complaints_on)
    rated = [await guest_request(hotel.base) for _ in range(BURST)]

    with tenant_context(hotel.tenant_id):
        async with _fast():
            ratings = await asyncio.gather(
                *(
                    feedback_api.rate_request(r.id, stay_id=hotel.base.stay_id, rating=DOWN)
                    for r in rated
                )
            )
            comments = await asyncio.gather(
                *(
                    feedback_api.add_comment(r.id, stay_id=hotel.base.stay_id, comment="грязно")
                    for r in rated
                )
            )

    assert all(answer.passed_to_staff for answer in [*ratings, *comments])
    found = await cards(hotel) if complaints_on else await feedback_cards(hotel.base)
    assert len(found) == BURST


async def test_burst_of_the_same_thumbs_down(hotel: ComplaintHotel) -> None:
    """Повторы ждут первую оценку на уникальном индексе — с соединением в руках."""
    request = await guest_request(hotel.base)

    with tenant_context(hotel.tenant_id):
        async with _fast():
            answers = await asyncio.gather(
                *(
                    feedback_api.rate_request(request.id, stay_id=hotel.base.stay_id, rating=DOWN)
                    for _ in range(BURST)
                )
            )

    assert all(answer.passed_to_staff for answer in answers)
    assert len(await cards(hotel)) == 1


async def test_burst_of_staff_actions_and_reads(hotel: ComplaintHotel) -> None:
    opened = [await complain(hotel, conversation_id=None) for _ in range(BURST)]

    with tenant_context(hotel.tenant_id):
        async with _fast():
            taken = await asyncio.gather(
                *(feedback_api.take_complaint(c.id, by=hotel.agent) for c in opened)
            )
            lists = await asyncio.gather(
                *(
                    feedback_api.list_complaints(by=hotel.agent, is_open=True, limit=BURST)
                    for _ in range(BURST)
                )
            )

    assert {complaint.state for complaint in taken} == {State.IN_PROGRESS}
    assert {len(found) for found in lists} == {BURST}


async def test_busy_refuses_before_writing_and_frees_the_slot(
    hotel: ComplaintHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(slots, "WAIT_SECONDS", 0.05)
    release = asyncio.Event()

    async def occupy() -> None:
        async with slots.feedback_slot():
            await release.wait()

    holders = [asyncio.create_task(occupy()) for _ in range(slots.FEEDBACK_SLOTS)]
    await asyncio.sleep(0)
    try:
        await expect_code(feedback_api.ERR_FEEDBACK_BUSY, complain(hotel, client_key="msg-1"))
    finally:
        release.set()
        await asyncio.gather(*holders)

    assert await cards(hotel) == []
    repeated = await complain(hotel, client_key="msg-1")
    assert (repeated.number, repeated.text) == (1, "всю ночь шумели соседи")


async def test_inner_call_shares_the_slot_and_a_child_task_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slots, "FEEDBACK_SLOTS", 1)
    monkeypatch.setattr(slots, "WAIT_SECONDS", 0.05)

    @slots.feedback_slot()
    async def inner() -> int:
        return 1

    async with slots.feedback_slot():
        assert [await inner(), await inner()] == [1, 1]
        await expect_code(feedback_api.ERR_FEEDBACK_BUSY, asyncio.create_task(inner()))
    assert await inner() == 1


def test_every_function_that_locks_a_complaint_takes_a_slot() -> None:
    """Новая функция `api.py`, берущая дело под блокировку, без места не проходит."""
    exported = [getattr(feedback_api, name) for name in feedback_api.__all__]
    locking = [
        function
        for function in exported
        if inspect.iscoroutinefunction(function)
        and "lock_complaint(" in inspect.getsource(function)
    ]

    assert feedback_api.take_complaint in locking
    assert [f.__name__ for f in locking if "@feedback_slot()" not in inspect.getsource(f)] == []
