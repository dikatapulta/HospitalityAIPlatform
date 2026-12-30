"""Подтверждение коллеги на общем экране стойки (spec 0103 §5–§6, §11 «Подписи»; #1565):
подпись смены и «Возвращено гостю» паролем подписанта в чужой сессии, те же правила, что в
своей; без флага отеля второго способа нет."""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.signature_models import HandoverSignature
from hospitality.modules.shift_handover.signature_reading import signature_aad
from hospitality.modules.shift_handover.tail_close import _subject
from hospitality.modules.shift_handover.tail_models import ShiftTail, ShiftTailEvent
from hospitality.modules.shift_handover.tail_store import event_aad
from hospitality.modules.shift_handover.tests.conftest import Hotel, configure
from hospitality.modules.shift_handover.tests.test_signatures import (  # noqa: F401  (фикстуры)
    frozen_with,
    problem,
    shared_redis,
    sign,
)
from hospitality.platform.field_encryption import decrypt_field
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import PASSWORD


@pytest.fixture
async def desk_hotel(hotel: Hotel, shared_redis: FakeRateLimitRedis) -> Hotel:
    await configure(hotel.tenant_id, signatures_enabled=True, colleague_confirm_enabled=True)
    return hotel


async def _quiet() -> None:
    """Уведомление «не записано» — здесь не о нём; его тест ниже."""


async def sign_here(
    hotel: Hotel,
    desk: StaffContext,
    signer: StaffContext,
    read: handover_api.HandoverRead,
    remark: str = "",
    password: str = PASSWORD,
    unrecorded: Callable[[], Awaitable[None]] = _quiet,
) -> handover_api.HandoverRead:
    number = read.revision.number
    with tenant_context(hotel.tenant_id):
        request = await handover_api.begin_colleague_signature(
            desk, read.id, signer.user_id, number, remark
        )
        return await handover_api.complete_colleague_signature(
            desk,
            read.id,
            signer.user_id,
            number,
            remark,
            challenge_id=request.challenge_id,
            password=password,
            unrecorded=unrecorded,
        )


async def return_here(
    hotel: Hotel,
    desk: StaffContext,
    signer: StaffContext,
    tail_id: uuid.UUID,
    unrecorded: Callable[[], Awaitable[None]] = _quiet,
) -> handover_api.TailRead:
    with tenant_context(hotel.tenant_id):
        request = await handover_api.begin_colleague_return(desk, tail_id, signer.user_id)
        return await handover_api.complete_colleague_return(
            desk,
            tail_id,
            signer.user_id,
            challenge_id=request.challenge_id,
            password=PASSWORD,
            unrecorded=unrecorded,
        )


async def test_desk_signs_itself_and_colleague_accepts_on_same_screen(desk_hotel: Hotel) -> None:
    """Сдающий — в своей сессии, принимающий — паролем на его экране: смена закрыта, подпись
    и закрытие — на принимающем, в доказательстве — чья сессия."""
    hotel = desk_hotel
    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk, hotel.senior])
    await sign(hotel, hotel.desk, read)
    closed = await sign_here(hotel, hotel.desk, hotel.second_desk, read, "Не хватает ключа")
    assert closed.status is handover_api.HandoverStatus.CLOSED
    assert closed.closed_by_user_id == hotel.second_desk.user_id
    accepted = closed.signatures[1]
    assert (accepted.user_id, accepted.side, accepted.method, accepted.remark) == (
        hotel.second_desk.user_id,
        handover_api.SignatureSide.IN,
        handover_api.SignatureMethod.PASSWORD,
        "Не хватает ключа",
    )
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            row = await session.scalar(
                select(HandoverSignature).where(
                    HandoverSignature.signer_user_id == hotel.second_desk.user_id
                )
            )
    assert row is not None and row.session_user_id == hotel.desk.user_id
    proof = json.loads(decrypt_field(row.proof_ciphertext, signature_aad(row, "proof_ciphertext")))
    assert (proof["method"], proof["session_user_id"]) == ("password", str(hotel.desk.user_id))

    # Поздняя подпись объявленного — тоже здесь; второй раз подписать нельзя.
    late = await sign_here(hotel, hotel.desk, hotel.senior, read)
    assert len(late.signatures) == 3
    assert (await problem(sign_here(hotel, hotel.desk, hotel.senior, read)))[0] == (
        "ERR-HANDOVER-002"
    )


async def test_same_rules_as_in_own_session(desk_hotel: Hotel) -> None:
    hotel = desk_hotel
    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk])
    with tenant_context(hotel.tenant_id):

        async def refused(
            signer: StaffContext,
            revision: int = 1,
            remark: str = "",
            session: StaffContext = hotel.senior,
        ) -> tuple[str, str | None]:
            return await problem(
                handover_api.begin_colleague_signature(
                    session, read.id, signer.user_id, revision, remark
                )
            )

        assert (await refused(hotel.manager))[0] == "ERR-HANDOVER-001"  # не в составе
        assert (await refused(hotel.maid))[0] == "ERR-HANDOVER-001"
        # У сессии без раздела второго способа нет.
        assert (await refused(hotel.desk, session=hotel.maid))[0] == "ERR-HANDOVER-001"
        assert (await refused(hotel.desk, revision=2))[0] == "ERR-HANDOVER-002"
        assert await refused(hotel.desk, remark="мелочь") == ("ERR-HANDOVER-004", "remark")
        # За себя — своим подтверждением.
        with pytest.raises(AppError) as own:
            await handover_api.begin_colleague_signature(hotel.desk, read.id, hotel.desk.user_id, 1)
        assert own.value.code == "ERR-AUTH-017"
    with pytest.raises(AppError) as wrong:
        await sign_here(hotel, hotel.senior, hotel.desk, read, password="wrong-password!")
    assert wrong.value.code == "ERR-AUTH-017"

    # Пока окно открыто, редакцию исправили: подпись к прежней не ложится.
    with tenant_context(hotel.tenant_id):
        request = await handover_api.begin_colleague_signature(
            hotel.senior, read.id, hotel.desk.user_id, 1
        )
        await handover_api.reopen(hotel.senior, read.id)
        again = await handover_api.freeze(hotel.senior, read.id)
        assert (
            await problem(
                handover_api.complete_colleague_signature(
                    hotel.senior,
                    read.id,
                    hotel.desk.user_id,
                    1,
                    "",
                    challenge_id=request.challenge_id,
                    password=PASSWORD,
                    unrecorded=_quiet,
                )
            )
        )[0] == "ERR-HANDOVER-002"
    assert again.signatures == ()


async def _deposit(hotel: Hotel) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        tail = await handover_api.open_tail(
            hotel.desk,
            handover_api.TailInput(
                rooms="305", kind=handover_api.TailKind.DEPOSIT, amount="20000", text="Депозит"
            ),
        )
    return tail.id


async def test_money_returned_is_confirmed_by_who_gave_it(desk_hotel: Hotel) -> None:
    hotel = desk_hotel
    tail_id = await _deposit(hotel)
    with tenant_context(hotel.tenant_id):
        options = {option.user_id for option in await handover_api.colleague_options(hotel.desk)}
        assert {hotel.second_desk.user_id, hotel.senior.user_id, hotel.manager.user_id} <= options
        assert not options & {hotel.desk.user_id, hotel.maid.user_id}
        assert (
            await problem(
                handover_api.begin_colleague_return(hotel.desk, tail_id, hotel.maid.user_id)
            )
        )[0] == "ERR-HANDOVER-001"

    closed = await return_here(hotel, hotel.desk, hotel.second_desk, tail_id)
    assert (closed.outcome, closed.closed_by_user_id) == (
        handover_api.TailOutcome.RETURNED,
        hotel.second_desk.user_id,
    )
    last = closed.events[-1]
    assert last.confirmed and last.actor_user_id == hotel.second_desk.user_id
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            row = await session.scalar(
                select(ShiftTailEvent).where(ShiftTailEvent.proof_ciphertext.is_not(None))
            )
    assert row is not None and row.proof_ciphertext is not None
    proof = json.loads(decrypt_field(row.proof_ciphertext, event_aad(row, "proof_ciphertext")))
    assert proof["session_user_id"] == str(hotel.desk.user_id)
    assert (await problem(return_here(hotel, hotel.desk, hotel.second_desk, tail_id)))[0] == (
        "ERR-HANDOVER-002"
    )


async def test_changed_tail_and_write_off_are_not_confirmed_here(desk_hotel: Hotel) -> None:
    hotel = desk_hotel
    tail_id = await _deposit(hotel)
    with tenant_context(hotel.tenant_id):
        request = await handover_api.begin_colleague_return(
            hotel.desk, tail_id, hotel.second_desk.user_id
        )
        change = handover_api.TailChange(name="amount", value="25000")
        await handover_api.change_tail(hotel.senior, tail_id, change)
        with pytest.raises(AppError) as stale:
            await handover_api.complete_colleague_return(
                hotel.desk,
                tail_id,
                hotel.second_desk.user_id,
                challenge_id=request.challenge_id,
                password=PASSWORD,
                unrecorded=_quiet,
            )
        assert stale.value.code == "ERR-AUTH-017"  # вызов был под прежнюю сумму
        async with session_scope() as session:
            tail = await session.get(ShiftTail, tail_id)
            assert tail is not None and tail.outcome is None
            shared = {
                outcome: _subject(tail, outcome).shared_screen
                for outcome in handover_api.TailOutcome
            }
    assert [outcome for outcome, allowed in shared.items() if allowed] == [
        handover_api.TailOutcome.RETURNED
    ]


@pytest.mark.parametrize(
    ("flags", "tail_too"),
    [({"signatures_enabled": True}, True), ({"colleague_confirm_enabled": True}, False)],
)
async def test_without_flag_second_way_is_absent(
    desk_hotel: Hotel, flags: dict[str, Any], tail_too: bool
) -> None:
    hotel = desk_hotel
    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk])
    tail_id = await _deposit(hotel)
    await configure(hotel.tenant_id, **flags)
    assert (await problem(sign_here(hotel, hotel.desk, hotel.second_desk, read)))[0] == (
        "ERR-HANDOVER-001"
    )
    if tail_too:
        assert (await problem(return_here(hotel, hotel.desk, hotel.second_desk, tail_id)))[0] == (
            "ERR-HANDOVER-001"
        )
        with tenant_context(hotel.tenant_id):
            assert (await problem(handover_api.colleague_options(hotel.desk)))[0] == (
                "ERR-HANDOVER-001"
            )


async def test_signer_is_told_whatever_broke_the_write(
    desk_hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пароль подошёл — и не только ERR-HANDOVER-002, а любой сбой записи доходит до
    подписанта, ровно раз; записалось или пароль не тот — «не записано» не говорят."""
    hotel = desk_hotel
    told: list[str] = []

    async def unrecorded() -> None:
        told.append("unrecorded")

    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk, hotel.senior])
    tail_id = await _deposit(hotel)
    with pytest.raises(AppError):
        await sign_here(hotel, hotel.desk, hotel.second_desk, read, "", "wrong!", unrecorded)
    await sign_here(hotel, hotel.desk, hotel.second_desk, read, unrecorded=unrecorded)
    assert told == []

    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError("database is down")

    for write in ("write_signature", "write_close"):
        monkeypatch.setattr(f"hospitality.modules.shift_handover.colleague.{write}", broken)
    with pytest.raises(RuntimeError):
        await sign_here(hotel, hotel.desk, hotel.senior, read, unrecorded=unrecorded)
    assert told == ["unrecorded"]
    with pytest.raises(RuntimeError):
        await return_here(hotel, hotel.desk, hotel.second_desk, tail_id, unrecorded)
    assert told == ["unrecorded"] * 2
