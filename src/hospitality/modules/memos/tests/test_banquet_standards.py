"""Стандарты банкетов (spec 0117 §6, §11; #1897): расчёт и округление, кто предлагает и утверждает,
какая версия действует."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.banquet_models import MemoBanquetStandard
from hospitality.modules.memos.banquet_schemas import calculate
from hospitality.modules.memos.tests import banquet
from hospitality.modules.memos.tests.banquet import (
    KITCHEN,
    KITCHEN_RULES,
    SERVICE,
    SUPPLY,
    approve,
    configured,
    norm,
    standard,
)
from hospitality.modules.memos.tests.conftest import IP, Hotel, guards_off, make_hotel
from hospitality.modules.memos.tests.payment import refusal
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.platform.staff_job_titles import set_member_job_title
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import PASSWORD

NOT_FOUND = (memos_api.ERR_MEMO_NOT_FOUND, "")
WRONG_STATE = (memos_api.ERR_MEMO_WRONG_STATE, "")
State = memos_api.StandardState


@pytest.mark.parametrize(
    ("guests", "people"), [(1, 1), (9, 1), (10, 1), (11, 2), (100, 10), (101, 11), (110, 11)]
)
def test_people_round_up(guests: int, people: int) -> None:
    rules = memos_api.KitchenRules(cooks=norm(10, "20000.50"))
    calc = calculate(rules, guests, Decimal(0))
    assert calc.staff[0].people == people and calc.total == people * Decimal("20000.50")


@pytest.mark.parametrize(
    ("amount", "percent", "total"),
    [
        ("1000000", "30", "300000.00"),
        ("0.10", "5", "0.01"),  # 0,005 — половина тиына вверх
        ("0.09", "5", "0.00"),
        ("333.33", "33.33", "111.10"),
    ],
)
def test_share_rounds_half_up_to_a_tiyn(amount: str, percent: str, total: str) -> None:
    calc = calculate(memos_api.SupplyRules(percent=Decimal(percent)), 7, Decimal(amount))
    assert calc.total == Decimal(total) and calc.staff == ()


def test_rules_are_checked() -> None:
    for wrong in (
        lambda: norm(0, "1"),
        lambda: norm(10, "0"),
        lambda: norm(10, "1.005"),
        lambda: memos_api.SupplyRules(percent=Decimal(0)),
        lambda: memos_api.SupplyRules(percent=Decimal(101)),
    ):
        with pytest.raises(ValidationError):
            wrong()


async def _read(hotel: Hotel, staff: StaffContext | None = None) -> memos_api.StandardsRead:
    config = await banquet.config_of(hotel)
    with tenant_context(hotel.tenant_id):
        return await memos_api.list_standards(staff or hotel.author, config)


async def test_version_acts_only_after_approval(hotel: Hotel) -> None:
    """Предложенная ждёт, утверждённая действует, прежняя остаётся в списке со своими числами."""
    await configured(hotel)
    await set_member_job_title(
        hotel.boss.user_id,
        hotel.tenant_id,
        "Генеральный менеджер",
        actor_user_id=hotel.other_manager.user_id,
    )
    await standard(hotel, KITCHEN_RULES, approved=False)
    [only] = (await _read(hotel)).standards[KITCHEN]
    assert (only.version, only.state, only.approved_at) == (1, State.PENDING, None)
    await approve(hotel, only.id)
    second = await standard(hotel, memos_api.KitchenRules(cooks=norm(20, "25000")), approved=False)
    found = await _read(hotel)
    assert [(row.version, row.state) for row in found.standards[KITCHEN]] == [
        (2, State.PENDING),
        (1, State.ACTIVE),
    ]
    await approve(hotel, second)
    rows = (await _read(hotel)).standards[KITCHEN]
    assert [(row.version, row.state) for row in rows] == [(2, State.ACTIVE), (1, State.PAST)]
    assert rows[1].rules == KITCHEN_RULES
    assert rows[0].approver_job_title == "Генеральный менеджер"
    assert rows[0].approved_by_id == hotel.boss.user_id
    assert rows[0].proof_status is ProofStatus.PASSWORD_ONLY
    assert found.standards[SERVICE] == [] == found.standards[SUPPLY]


async def test_who_proposes_and_who_approves(hotel: Hotel) -> None:
    """Предлагает тот, кто ведёт банкеты, или менеджер; утверждает названный в настройке — менеджер
    сам себе ставку не утвердит. Посторонний стандартов не видит."""
    await configured(hotel)
    with tenant_context(hotel.tenant_id):
        by_manager = await memos_api.propose_standard(hotel.other_manager, KITCHEN_RULES)
    for staff in (hotel.signer_a, hotel.senior, hotel.outsider):
        proposal = memos_api.propose_standard(staff, KITCHEN_RULES)
        assert await refusal(hotel, proposal) == NOT_FOUND
        config = await banquet.config_of(hotel)
        assert await refusal(hotel, memos_api.list_standards(staff, config)) == NOT_FOUND
    for staff in (hotel.author, hotel.other_manager, hotel.outsider):
        call = memos_api.begin_standard_approval(staff, by_manager)
        assert await refusal(hotel, call) == NOT_FOUND
    rights = [
        (view.can_propose, view.can_approve)
        for view in [await _read(hotel, who) for who in (hotel.author, hotel.boss)]
    ]
    assert rights == [(True, False), (True, True)]
    await approve(hotel, by_manager)
    foreign = await make_hotel("hotel-standards-other")
    await configured(foreign)
    call = memos_api.begin_standard_approval(foreign.boss, by_manager)
    assert await refusal(foreign, call) == NOT_FOUND
    assert (await _read(foreign)).standards[KITCHEN] == []


async def test_only_the_latest_proposal_is_approved(hotel: Hotel) -> None:
    """Пока открытую версию читали, предложили другую: подтверждение прежней не проходит. Дважды не
    утверждают, те же числа вторично не предлагают."""
    await configured(hotel)
    first = await standard(hotel, KITCHEN_RULES, approved=False)
    same = memos_api.propose_standard(hotel.boss, KITCHEN_RULES)
    assert await refusal(hotel, same) == (VALIDATION_ERROR_CODE, "unchanged")
    with tenant_context(hotel.tenant_id):
        opened = await memos_api.begin_standard_approval(hotel.boss, first)
    second = await standard(hotel, memos_api.KitchenRules(cooks=norm(20, "25000")), approved=False)
    answer = memos_api.PasswordAnswer(
        challenge_id=opened.challenge_id, password=PASSWORD, client_ip=IP
    )
    call = memos_api.complete_standard_approval(hotel.boss, first, answer)
    assert await refusal(hotel, call) == WRONG_STATE
    assert await refusal(hotel, memos_api.begin_standard_approval(hotel.boss, first)) == WRONG_STATE
    await approve(hotel, second)
    again = memos_api.begin_standard_approval(hotel.boss, second)
    assert await refusal(hotel, again) == WRONG_STATE
    unknown = memos_api.begin_standard_approval(hotel.boss, uuid.uuid4())
    assert await refusal(hotel, unknown) == NOT_FOUND


async def test_edited_numbers_do_not_match_the_approval(hotel: Hotel) -> None:
    """Ставку поправили в базе после «Утвердить» — на странице видно, что подтверждение не о ней."""
    await configured(hotel)
    standard_id = await standard(hotel, KITCHEN_RULES)
    with tenant_context(hotel.tenant_id):
        async with guards_off(), session_scope() as session:
            row = await session.scalar(
                select(MemoBanquetStandard).where(MemoBanquetStandard.id == standard_id)
            )
            assert row is not None
            row.rules = memos_api.KitchenRules(cooks=norm(40, "90000")).model_dump(mode="json")
    [found] = (await _read(hotel)).standards[KITCHEN]
    assert found.proof_status is ProofStatus.MISMATCH
