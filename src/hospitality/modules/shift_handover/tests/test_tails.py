"""Хвосты передачи смены (spec 0103 §5, §11 «Хвосты»): история только растёт; «Списано»
и «Внесено по ошибке» у хвоста с суммой сотруднику — отказ; выезд ставит отметку один раз;
хвост не переходит на следующего гостя номера; номер карты вырезан; валюта по виду."""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.guests import api as guests_api
from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.tail_models import ShiftTail
from hospitality.modules.shift_handover.tests.conftest import Hotel, configure, member
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

IP = "10.0.0.7"
Kind = handover_api.TailKind
Outcome = handover_api.TailOutcome
CARD = "4111 1111 1111 1111"


@pytest.fixture
def shared_redis() -> Iterator[FakeRateLimitRedis]:
    """Вызов подтверждения живёт между `begin` и `complete` (канон `test_correction.py`)."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield fake


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def problem(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    assert caught.value.code == "ERR-HANDOVER-004" and caught.value.details
    return str(caught.value.details[0]["problem"])


def tail(rooms: str, kind: Kind, amount: str = "", currency: str = "", text: str = "") -> Any:
    return handover_api.TailInput(
        rooms=rooms, kind=kind, amount=amount, currency=currency, text=text or "Суть хвоста"
    )


async def with_opera(hotel: Hotel) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "pms_source": "opera_report",
            "shift_handover": {"enabled": True, "banks": ("Банк Альфа",)},
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, hotel.tenant_id, config)


async def logged_desk(hotel: Hotel) -> StaffContext:
    """Ресепшен с настоящей сессией: подтверждение паролем сверяет её."""
    login = unique_login()
    await create_staff_user(
        login, tenant_id=hotel.tenant_id, role=StaffRole.STAFF, service_keys=("reception",)
    )
    return (await staff_member(hotel.tenant_id, "hotel-handover", staff_login=login)).context


async def test_open_change_note_close_reopen_grow_history(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        opened = await handover_api.open_tail(
            hotel.desk,
            tail(" 305 ", Kind.PAY_LATER, "15 000", text=f"Доплатит утром, карта {CARD}"),
        )
        assert (opened.rooms, opened.amount, opened.currency) == ("305", Decimal(15000), "KZT")
        assert opened.text is not None and "1111 1111 1111 1111" not in opened.text
        assert "****1111" in opened.text
        changed = await handover_api.change_tail(
            hotel.second_desk, opened.id, handover_api.TailChange(name="amount", value="12000")
        )
        assert changed.amount == Decimal(12000)
        await handover_api.add_note(hotel.desk, opened.id, handover_api.TailNote(text="Звонили"))
        closed = await handover_api.close_tail(hotel.desk, opened.id, Outcome.PAID)
        assert closed.outcome is Outcome.PAID
        assert await code(handover_api.close_tail(hotel.desk, opened.id, Outcome.PAID)) == (
            "ERR-HANDOVER-002"
        )
        reopened = await handover_api.reopen_tail(hotel.second_desk, opened.id)
    events = [(event.event.value, event.field) for event in reopened.events]
    assert events == [
        ("opened", None),
        ("changed", "amount"),
        ("note", None),
        ("closed", None),
        ("reopened", None),
    ]
    assert reopened.events[1].before == "15000.00 KZT"
    assert reopened.events[1].after == "12000.00 KZT"
    assert reopened.events[2].text == "Звонили"
    assert reopened.outcome is None


async def test_required_fields_and_currency_by_kind(hotel: Hotel) -> None:
    desk = hotel.desk
    with tenant_context(hotel.tenant_id):
        assert await problem(handover_api.open_tail(desk, tail("", Kind.FINE))) == "rooms"
        empty = tail("305", Kind.FINE).model_copy(update={"text": "  "})
        assert await problem(handover_api.open_tail(desk, empty)) == "text_required"
        assert await problem(handover_api.open_tail(desk, tail("305", Kind.FINE, "0"))) == "amount"
        deposit_usd = tail("305", Kind.DEPOSIT, "100", "USD")
        assert await problem(handover_api.open_tail(desk, deposit_usd)) == "currency"
        valuables = await handover_api.open_tail(desk, tail("306", Kind.VALUABLES, "300", "usd"))
        assert (valuables.amount, valuables.currency) == (Decimal(300), "USD")
        to_deposit = handover_api.TailChange(name="kind", value="deposit")
        assert await problem(handover_api.change_tail(desk, valuables.id, to_deposit)) == (
            "currency"
        )
        await handover_api.open_tail(desk, tail("307", Kind.DEPOSIT, "20000"))
        await handover_api.open_tail(desk, tail("308", Kind.LATE_CHECKOUT))
        board = await handover_api.tail_board(desk)
        assert await code(handover_api.tail_board(hotel.maid)) == "ERR-HANDOVER-001"
    assert [(total.currency, total.amount) for total in board.totals] == [
        ("KZT", Decimal(20000)),
        ("USD", Decimal(300)),
    ]
    assert [item.rooms for item in board.open] == ["306", "307", "308"]


async def test_write_off_and_mistake_with_amount_are_senior_with_confirmation(
    hotel: Hotel, shared_redis: FakeRateLimitRedis
) -> None:
    manager = (
        await staff_member(hotel.tenant_id, "hotel-handover", role=StaffRole.MANAGER)
    ).context
    with tenant_context(hotel.tenant_id):
        fine = await handover_api.open_tail(hotel.desk, tail("401", Kind.FINE, "5000"))
        # Убрать сумму перед закрытием не помогает: сумма была — правила «Списано».
        await handover_api.change_tail(
            hotel.desk, fine.id, handover_api.TailChange(name="amount", value="")
        )
        for outcome in (Outcome.WRITTEN_OFF, Outcome.MISTAKE):
            assert await code(handover_api.close_tail(hotel.desk, fine.id, outcome)) == (
                "ERR-HANDOVER-005"
            )
            assert await code(handover_api.begin_tail_close(hotel.desk, fine.id, outcome)) == (
                "ERR-HANDOVER-005"
            )
        assert await problem(handover_api.close_tail(manager, fine.id, Outcome.WRITTEN_OFF)) == (
            "confirmation"
        )
        request = await handover_api.begin_tail_close(manager, fine.id, Outcome.WRITTEN_OFF)
        answer = handover_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        closed = await handover_api.complete_tail_close(
            manager, fine.id, Outcome.WRITTEN_OFF, answer
        )
        assert closed.outcome is Outcome.WRITTEN_OFF
        assert closed.events[-1].confirmed
        # Хвост без суммы «Внесено по ошибке» закрывает любой сотрудник, без подтверждения.
        plain = await handover_api.open_tail(hotel.desk, tail("402", Kind.OTHER))
        assert (await handover_api.close_tail(hotel.desk, plain.id, Outcome.MISTAKE)).outcome is (
            Outcome.MISTAKE
        )


async def test_returned_needs_confirmation_of_the_giver_and_a_fresh_tail(
    hotel: Hotel, shared_redis: FakeRateLimitRedis
) -> None:
    desk = await logged_desk(hotel)
    with tenant_context(hotel.tenant_id):
        deposit = await handover_api.open_tail(desk, tail("501", Kind.DEPOSIT, "20000"))
        assert await problem(handover_api.close_tail(desk, deposit.id, Outcome.RETURNED)) == (
            "confirmation"
        )
        assert await problem(handover_api.begin_tail_close(desk, deposit.id, Outcome.PAID)) == (
            "outcome"
        )
        request = await handover_api.begin_tail_close(desk, deposit.id, Outcome.RETURNED)
        # Пока окно открыто, хвост изменили — подтверждение к прежнему хвосту не подходит.
        await handover_api.change_tail(
            hotel.second_desk, deposit.id, handover_api.TailChange(name="amount", value="25000")
        )
        answer = handover_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        assert await code(
            handover_api.complete_tail_close(desk, deposit.id, Outcome.RETURNED, answer)
        ) in ("ERR-AUTH-017", "ERR-HANDOVER-002")
        again = await handover_api.begin_tail_close(desk, deposit.id, Outcome.RETURNED)
        answer = handover_api.PasswordAnswer(
            challenge_id=again.challenge_id, password=PASSWORD, client_ip=IP
        )
        closed = await handover_api.complete_tail_close(desk, deposit.id, Outcome.RETURNED, answer)
    assert (closed.outcome, closed.closed_by_user_id) == (Outcome.RETURNED, desk.user_id)


async def test_checkout_marks_once_and_the_next_guest_does_not_inherit(hotel: Hotel) -> None:
    await with_opera(hotel)
    leaving = utc_now() + timedelta(days=1)
    with tenant_context(hotel.tenant_id):
        first = await guests_api.check_in(
            guests_api.StayCheckIn(room_number="601", check_out_at=leaving)
        )
        linked = await handover_api.open_tail(hotel.desk, tail("601", Kind.PAY_LATER, "9000"))
        several = await handover_api.open_tail(hotel.desk, tail("601, 602", Kind.FINE))
        assert (linked.stay_linked, several.stay_linked) == (True, False)
        await guests_api.check_out(first.stay.id)
        event = guests_api.StayCheckedOut(stay_id=first.stay.id, room_number="601")
        await handover_api.on_stay_checked_out(event)
        async with session_scope() as session:
            marked = await session.get(ShiftTail, linked.id)
            assert marked is not None and marked.guest_left_at is not None
            first_mark = marked.guest_left_at
        await handover_api.on_stay_checked_out(event)
        second = await guests_api.check_in(
            guests_api.StayCheckIn(room_number="601", check_out_at=leaving)
        )
        board = await handover_api.tail_board(hotel.desk)
        assert await handover_api.count_departed_open() == 1
        assert await handover_api.stays_with_open_tails([first.stay.id, second.stay.id]) == {
            first.stay.id
        }
        async with session_scope() as session:
            again = await session.scalar(select(ShiftTail).where(ShiftTail.id == linked.id))
            assert again is not None and again.guest_left_at == first_mark
    assert board.open[0].id == linked.id and board.open[0].departed_open


async def test_without_opera_no_stay_link(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await guests_api.check_in(
            guests_api.StayCheckIn(room_number="701", check_out_at=utc_now() + timedelta(days=1))
        )
        opened = await handover_api.open_tail(hotel.desk, tail("701", Kind.PAY_LATER))
    assert not opened.stay_linked


async def test_tails_are_isolated_by_tenant(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        opened = await handover_api.open_tail(hotel.desk, tail("801", Kind.FINE))
    other_id = await _other_hotel()
    other = await member(other_id, "hotel-other")
    with tenant_context(other_id):
        assert (await handover_api.tail_board(other)).open == ()
        assert await code(handover_api.reopen_tail(other, opened.id)) == "ERR-HANDOVER-001"


async def _other_hotel() -> Any:
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-other", name="hotel-other")
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
    await configure(tenant_id)
    return tenant_id
