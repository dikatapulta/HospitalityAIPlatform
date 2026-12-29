"""Вход гостя по ссылке заезда (spec 0101 §4, §10 «Ссылка заезда»).

До дня заезда — ни сессии, ни счёта; со дня заезда верная комната привязывает и пишет
согласие; без проживания брони — один ответ и попытки не считаются; неверные номера
запирают ссылку, и параллельная пачка догадок мимо замка не проходит; перевыпуск кода
и выезд гасят, в том числе перевыпуск в пути; чужая бронь в той же комнате не
привязывается; два устройства и семья разом; лимит по паре «отель, комната».
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests import api as guests_api
from hospitality.modules.guests.models import ConsentRecord, Stay, StayAccessCode, StayBindLink
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.api import ArrivalEntryOutcome as Outcome
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    FakeRateLimitRedis,
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import (  # noqa: F401  (фикстуры для pytest)
    add_hotel,
    check_in_booking,
    check_out_booking,
    hotel,
    invite_links,
    invites,
    issue,
    pms,
    report,
    today,
)


@pytest.fixture(autouse=True)
def _fake_rate_limit() -> Iterator[None]:
    """Свой MonkeyPatch — канон `staff_portal/tests/conftest.py::_fake_rate_limit`."""
    patcher = pytest.MonkeyPatch()
    redis = FakeRateLimitRedis()
    patcher.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
    yield
    patcher.undo()


async def enter(
    hotel: uuid.UUID, token: str, room: str, *, session_token: str | None = None
) -> prearrival_api.ArrivalLinkEntryResult:
    with tenant_context(hotel):
        return await prearrival_api.enter_by_arrival_link(
            prearrival_api.ArrivalLinkEntry(
                token=token,
                room_number=room,
                identity_external_id=str(uuid.uuid4()),
                consent_version="1.0",
                current_session_token=session_token,
            )
        )


async def attempts(hotel: uuid.UUID, booking_ref: str) -> list[int]:
    invite = (await invites(hotel))[booking_ref]
    return [link.room_attempts for link in await invite_links(hotel, invite.id)]


async def test_before_arrival_day_no_session_no_attempts(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    tomorrow = today() + timedelta(days=1)
    await report(pms, hotel, ("A1", tomorrow))
    token = await issue(hotel, "A1")

    result = await enter(hotel, token, "305")

    assert (result.outcome, result.arrival_date, result.grant) == (
        Outcome.TOO_EARLY,
        tomorrow,
        None,
    )
    assert await attempts(hotel, "A1") == [0]


async def test_without_stay_one_answer_and_no_attempts(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")

    outcomes = [(await enter(hotel, token, room)).outcome for room in ("305", "999", "1")]

    assert outcomes == [Outcome.NOT_IN_HOUSE] * 3
    assert await attempts(hotel, "A1") == [0]


async def test_right_room_binds_writes_consent_and_asks_room_later(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "A1")

    result = await enter(hotel, token, " 305 ")

    assert result.outcome == Outcome.OK and result.grant is not None
    with tenant_context(hotel):
        assert await guests_api.resolve_session(result.grant.session_token) is not None
        async with session_scope() as session:
            link = await session.scalar(select(StayBindLink))
            consents = await session.scalar(select(func.count()).select_from(ConsentRecord))
        # Каноническая привязка без комнаты: новое устройство — отказ, тот же браузер — да.
        bind = guests_api.GuestSessionBind(
            bind_token=token, identity_external_id=str(uuid.uuid4()), consent_version="1.0"
        )
        assert await guests_api.start_guest_session_by_bind_link(bind) is None
        same_browser = bind.model_copy(update={"current_session_token": result.grant.session_token})
        assert await guests_api.start_guest_session_by_bind_link(same_browser) is not None
    assert link is not None and (link.stay_id, link.ask_room) == (result.grant.stay_id, True)
    assert consents == 1
    assert (await invites(hotel))["A1"].attached_stay_id == result.grant.stay_id


async def test_five_wrong_rooms_lock_the_link(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "A1")

    outcomes = [(await enter(hotel, token, f"40{n}")).outcome for n in range(5)]

    assert outcomes == [Outcome.WRONG_ROOM] * 4 + [Outcome.LOCKED]
    # Замок — отметкой на ссылке: верный номер слышит `locked` сразу, без ожидания мест.
    invite = (await invites(hotel))["A1"]
    assert [link.locked_at is not None for link in await invite_links(hotel, invite.id)] == [True]
    assert (await enter(hotel, token, "305")).outcome == Outcome.LOCKED
    assert await attempts(hotel, "A1") == [5]


async def test_parallel_batch_of_guesses_does_not_pass_the_lock(
    pms: FakePmsAdapter, hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пачка в 60 догадок разом: проверено не больше пяти неверных номеров."""
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "340", "A1")
    checked: list[str] = []
    attach = guests_api.attach_arrival_link

    async def spy(data: guests_api.ArrivalLinkAttach) -> guests_api.ArrivalLinkAttachResult:
        checked.append(data.room_number)
        return await attach(data)

    monkeypatch.setattr("hospitality.modules.guests.api.attach_arrival_link", spy)

    outcomes = [
        result.outcome
        for result in await asyncio.gather(*(enter(hotel, token, str(300 + n)) for n in range(60)))
    ]

    assert len([room for room in checked if room != "340"]) <= 5
    assert outcomes.count(Outcome.OK) == checked.count("340")
    assert outcomes.count(Outcome.WRONG_ROOM) <= 4
    assert (await attempts(hotel, "A1"))[0] <= 5


async def test_family_at_once_after_typos_all_enter(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    """Четыре опечатки, затем трое разом: место в пределе одно, верные номера его возвращают."""
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "A1")
    for n in range(4):
        assert (await enter(hotel, token, f"40{n}")).outcome == Outcome.WRONG_ROOM

    results = await asyncio.gather(*(enter(hotel, token, "305") for _ in range(3)))

    assert [result.outcome for result in results] == [Outcome.OK] * 3
    assert await attempts(hotel, "A1") == [4]


async def test_wrong_rooms_also_count_per_hotel_room(
    pms: FakePmsAdapter, hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hospitality.modules.prearrival.links._room_limit", lambda: (2, 600))
    await report(pms, hotel, ("A1", today()), ("B1", today()))
    token_a, token_b = await issue(hotel, "A1"), await issue(hotel, "B1")
    await check_in_booking(pms, hotel, "305", "A1")
    await check_in_booking(pms, hotel, "410", "B1")

    assert [(await enter(hotel, token_a, "410")).outcome for _ in range(2)] == [
        Outcome.WRONG_ROOM
    ] * 2

    assert (await enter(hotel, token_b, "410")).outcome == Outcome.LOCKED
    assert (await enter(hotel, token_a, "305")).outcome == Outcome.OK


async def test_code_reissue_refuses_links_and_check_out_expires(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()), ("B1", today()))
    email_a, paper_a = (
        await issue(hotel, "A1"),
        await issue(hotel, "A1", prearrival_api.LinkDelivery.PAPER),
    )
    token_b = await issue(hotel, "B1")
    await check_in_booking(pms, hotel, "305", "A1")
    await check_in_booking(pms, hotel, "410", "B1")
    assert (await enter(hotel, email_a, "305")).outcome == Outcome.OK
    assert (await enter(hotel, token_b, "410")).outcome == Outcome.OK
    with tenant_context(hotel):
        async with session_scope() as session:
            stay_a = await session.scalar(select(Stay.id).where(Stay.pms_booking_ref == "A1"))
        assert stay_a is not None
        await guests_api.reissue_access_code(stay_a)

    assert (await enter(hotel, email_a, "305")).outcome == Outcome.EXPIRED
    assert (await enter(hotel, paper_a, "305")).outcome == Outcome.EXPIRED

    await check_out_booking(pms, hotel, "B1")
    assert (await enter(hotel, token_b, "410")).outcome == Outcome.EXPIRED


async def test_reissue_in_flight_refuses_the_link(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    """Перевыпуск уже погасил код, но не закончил: вход ждёт его и ссылку не привязывает."""
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "A1")
    with tenant_context(hotel):
        async with session_scope() as session:
            stay_id = await session.scalar(select(Stay.id).where(Stay.pms_booking_ref == "A1"))
            await session.execute(
                update(StayAccessCode)
                .where(StayAccessCode.stay_id == stay_id, StayAccessCode.revoked_at.is_(None))
                .values(revoked_at=utc_now())
            )
            entry = asyncio.create_task(enter(hotel, token, "305"))
            await asyncio.sleep(0.5)
            assert not entry.done()

    assert (await entry).outcome == Outcome.EXPIRED
    with tenant_context(hotel):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(StayBindLink)) == 0


async def test_other_booking_in_the_same_room_does_not_bind(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "OTHER")  # гость подселён к чужой брони

    assert (await enter(hotel, token, "305")).outcome == Outcome.NOT_IN_HOUSE
    with tenant_context(hotel):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(StayBindLink)) == 0


async def test_two_devices_at_once_both_enter(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    await check_in_booking(pms, hotel, "305", "A1")

    results = await asyncio.gather(enter(hotel, token, "305"), enter(hotel, token, "305"))

    assert [result.outcome for result in results] == [Outcome.OK, Outcome.OK]
    with tenant_context(hotel):
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(StayBindLink)) == 1


async def test_other_hotel_and_disabled_links(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()))
    token = await issue(hotel, "A1")
    other = await add_hotel("hotel-other")
    quiet = await add_hotel("hotel-quiet", links=False)

    assert (await enter(other, token, "305")).outcome == Outcome.EXPIRED
    with pytest.raises(AppError) as error:
        await enter(quiet, token, "305")
    assert error.value.code == prearrival_api.ERR_PREARRIVAL_LINKS_DISABLED
