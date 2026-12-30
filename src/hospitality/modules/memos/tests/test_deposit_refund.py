"""Шаблон «Возврат депозита за банкет» (spec 0095 §10, PR 2 серии #1397): расчёт, маршрут шагами
из настройки отеля, решение ГМ и подпись исполнителя; подмена решения или расчёта в базе ломает
доказательства. Редакции — PR 3, экраны — PR 4."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.codec import memo_body, memo_deposit, seal_deposit
from hospitality.modules.memos.models import Memo, MemoSignature
from hospitality.modules.memos.tests.conftest import (
    Hotel,
    act,
    configure,
    draft,
    guards_off,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.platform.memo_config import MemoTemplate, ensure_valid_memo_templates
from hospitality.platform.memo_deposit_config import DepositRefundTemplate, DepositTier
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import SoftAuthenticator

Status = memos_api.MemoStatus
Decision = memos_api.DepositDecision
KEY = "deposit_refund"
TIERS = (DepositTier(within_days=3, percent=100), DepositTier(within_days=7, percent=50))
EVENT = date(2026, 12, 20)


def _fields(
    cancel: date = date(2026, 12, 15), prepayment: str = "150000"
) -> memos_api.DepositFields:
    return memos_api.DepositFields(
        event_date=EVENT, cancel_date=cancel, prepayment=Decimal(prepayment)
    )


def _calc(cancel: date, prepayment: str = "100.01") -> memos_api.DepositCalc:
    return memos_api.calculate_deposit(_fields(cancel, prepayment), TIERS)


def test_calculation_picks_the_nearest_rule_and_rounds_to_tiyn() -> None:
    """Ровно на границе — то правило, на день дальше — следующее; дальше всех — 0 %; отмена
    в день мероприятия и после — 0 дней; удержание до тиына половиной вверх (§3)."""
    assert (_calc(date(2026, 12, 13)).days, _calc(date(2026, 12, 13)).percent) == (7, 50)
    assert (_calc(date(2026, 12, 12)).within_days, _calc(date(2026, 12, 12)).percent) == (None, 0)
    assert _calc(date(2026, 12, 17)).percent == 100
    assert _calc(date(2026, 12, 16)).percent == 50
    assert (_calc(EVENT).days, _calc(date(2026, 12, 25)).days) == (0, 0)
    half = _calc(date(2026, 12, 14), "100.01")  # 50,005 → 50,01
    assert (half.retained, half.refund) == (Decimal("50.01"), Decimal("50.00"))
    nothing = _calc(date(2026, 11, 1))
    assert (nothing.retained, nothing.refund) == (Decimal("0.00"), Decimal("100.01"))


def test_rules_and_reserved_key_are_validated() -> None:
    """Сроки не повторяются, ближе к мероприятию — процент не меньше; ключ шаблона занят."""
    people = {
        "check_ids": [uuid.uuid4()],
        "decider_id": uuid.uuid4(),
        "execute_ids": [uuid.uuid4()],
    }
    for tiers in ([(3, 50), (3, 60)], [(3, 40), (7, 50)]):
        with pytest.raises(ValidationError):
            DepositRefundTemplate.model_validate(
                {**people, "tiers": [{"within_days": d, "percent": p} for d, p in tiers]}
            )
    ordered = DepositRefundTemplate.model_validate(
        {**people, "tiers": [t.model_dump() for t in TIERS[::-1]]}
    )
    assert ordered.tiers == TIERS
    with pytest.raises(ValidationError):
        DepositRefundTemplate.model_validate({**people, "decider_id": None})
    with pytest.raises(ValueError, match="reserved"):
        ensure_valid_memo_templates((MemoTemplate(key=KEY, title="Возврат", body="…"),))
    with pytest.raises(ValidationError):
        memos_api.DecideIntent(decision=Decision.OTHER)


async def _setup(
    hotel: Hotel,
    *,
    check: tuple[StaffContext, ...] | None = None,
    decider: StaffContext | None = None,
    execute: tuple[StaffContext, ...] | None = None,
    tiers: tuple[DepositTier, ...] = TIERS,
    enabled: bool = True,
) -> None:
    """Флаг и настройка: проверка — signer_a, решение — boss, исполнение — signer_a (один
    человек на двух шагах, как главбух)."""
    template = DepositRefundTemplate(
        tiers=tiers,
        check_ids=tuple(s.user_id for s in (check or (hotel.signer_a,))),
        decider_id=(decider or hotel.boss).user_id,
        execute_ids=tuple(s.user_id for s in (execute or (hotel.signer_a,))),
    )
    await configure(
        hotel.tenant_id, memo_deposit_refund_enabled=enabled, memo_deposit_refund=template
    )


def _draft(
    fields: memos_api.DepositFields | None = None, body: str = "Заказчик: ТОО «Банкет»"
) -> memos_api.MemoDraftInput:
    return memos_api.MemoDraftInput(
        template_key=KEY, title="Возврат депозита за банкет", body=body, deposit=fields or _fields()
    )


async def _reason(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return str((error.value.details or [{}])[0]["reason"])


async def _code(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return error.value.code


async def _sent(hotel: Hotel, fields: memos_api.DepositFields | None = None) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, _draft(fields))
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    return memo_id


async def _card(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(staff, memo_id)


async def _devices(hotel: Hotel) -> dict[uuid.UUID, SoftAuthenticator]:
    return {s.user_id: await _device(s) for s in (hotel.signer_a, hotel.boss)}


async def test_memo_goes_by_steps_to_execution_and_proofs_hold(hotel: Hotel) -> None:
    """Проверка → решение → исполнение: один человек на шагах 1 и 3 — две строки листа;
    решение и подпись исполнителя ключом сходятся; итог — `approved` («Принята к исполнению»)."""
    await _setup(hotel)
    keys = await _devices(hotel)
    memo_id = await _sent(hotel)
    card = await _card(hotel, hotel.author, memo_id)
    route = sorted((row.stage, row.user_id) for row in card.signatures if row.stage is not None)
    assert route == sorted(
        [(1, hotel.signer_a.user_id), (2, hotel.boss.user_id), (3, hotel.signer_a.user_id)]
    )
    assert card.deposit is not None and card.deposit.calc.percent == 50 and card.current_stage == 1

    a, boss = hotel.signer_a, hotel.boss
    assert (
        await act(hotel, a, memo_id, memos_api.SignIntent(revision=1), device=keys[a.user_id])
        is Status.SIGNING
    )
    with tenant_context(hotel.tenant_id):
        waiting = await memos_api.list_memos(boss, memos_api.MemoBox.WAITING)
        assert [row.id for row in waiting] == [memo_id]
        assert await _code(
            memos_api.begin_action(boss, memo_id, memos_api.SignIntent(revision=1))
        ) == (memos_api.ERR_MEMO_WRONG_STATE)
    decide = memos_api.DecideIntent(
        decision=Decision.BY_RULES, comment="По пункту 3 инструкции", revision=1
    )
    assert await act(hotel, boss, memo_id, decide, device=keys[boss.user_id]) is Status.SIGNING
    with tenant_context(hotel.tenant_id):
        late = memos_api.begin_action(a, memo_id, decide)
        assert await _code(late) == memos_api.ERR_MEMO_WRONG_STATE
    assert (
        await act(hotel, a, memo_id, memos_api.SignIntent(revision=1), device=keys[a.user_id])
        is Status.APPROVED
    )

    card = await _card(hotel, hotel.author, memo_id)
    assert card.content_intact
    rows = {(row.user_id, row.stage): row for row in card.signatures}
    decided = rows[(boss.user_id, 2)]
    assert (decided.decision, decided.comment) == (Decision.BY_RULES, "По пункту 3 инструкции")
    assert {row.proof_status for row in card.signatures} == {ProofStatus.VERIFIED}

    # Подмена варианта в базе ломает доказательство ГМ и исполнителя (§10).
    with tenant_context(hotel.tenant_id):
        async with guards_off(), session_scope() as session:
            await session.execute(
                update(MemoSignature)
                .where(MemoSignature.memo_id == memo_id, MemoSignature.stage == 2)
                .values(decision=Decision.NO_RETENTION)
            )
    card = await _card(hotel, hotel.author, memo_id)
    statuses = {(row.user_id, row.stage): row.proof_status for row in card.signatures}
    assert statuses[(boss.user_id, 2)] is ProofStatus.MISMATCH
    assert statuses[(a.user_id, 3)] is ProofStatus.MISMATCH
    assert statuses[(a.user_id, 1)] is ProofStatus.VERIFIED


async def test_changed_sum_in_database_breaks_every_proof(hotel: Hotel) -> None:
    """Сумма — часть подписанного содержимого (`deposit:`): правка в базе — `content_intact`
    false и автор не сходится."""
    await _setup(hotel)
    memo_id = await _sent(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get(Memo, memo_id)
            assert memo is not None
            record = memo_deposit(memo)
            assert record is not None
            calc = record.calc.model_copy(update={"retained": Decimal("1.00")})
            memo.deposit_ciphertext = seal_deposit(memo, record.model_copy(update={"calc": calc}))
    card = await _card(hotel, hotel.author, memo_id)
    assert card.content_intact is False
    author = next(row for row in card.signatures if row.stage is None)
    assert author.proof_status is ProofStatus.MISMATCH


async def test_rules_changed_after_sending_do_not_touch_the_memo(hotel: Hotel) -> None:
    """Расчёт ложится отправкой: правка правил потом его не меняет (§3)."""
    await _setup(hotel)
    memo_id = await _sent(hotel)
    await _setup(hotel, tiers=(DepositTier(within_days=30, percent=10),))
    card = await _card(hotel, hotel.author, memo_id)
    assert card.deposit is not None and card.deposit.calc.percent == 50 and card.content_intact


async def test_author_leaves_the_check_step_but_not_the_execution(hotel: Hotel) -> None:
    """Автор — единственный на проверке: шаг пропущен, записка сразу у ГМ; на исполнении
    автор остаётся (ревью PR #1403): его отправка решения ГМ не видела."""
    await _setup(hotel, check=(hotel.author,), execute=(hotel.author, hotel.signer_b))
    memo_id = await _sent(hotel)
    card = await _card(hotel, hotel.author, memo_id)
    stages = sorted((row.stage, row.user_id) for row in card.signatures if row.stage is not None)
    assert card.current_stage == 2
    assert stages == sorted(
        [(2, hotel.boss.user_id), (3, hotel.author.user_id), (3, hotel.signer_b.user_id)]
    )
    decide = memos_api.DecideIntent(decision=Decision.NO_RETENTION, revision=1)
    await act(hotel, hotel.boss, memo_id, decide)
    await act(hotel, hotel.signer_b, memo_id, memos_api.SignIntent(revision=1))
    assert (
        await act(hotel, hotel.author, memo_id, memos_api.SignIntent(revision=1)) is Status.APPROVED
    )


async def test_sending_refuses_a_broken_route(hotel: Hotel) -> None:
    """Автор — ГМ шаблона, ушедший с шага, снятый флаг — отказ отправки (§4)."""
    await _setup(hotel, decider=hotel.author)
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, _draft())
        send = memos_api.SendIntent()
        assert (
            await _reason(memos_api.begin_action(hotel.author, memo_id, send)) == "author_decides"
        )
    await _setup(hotel, execute=(hotel.outsider,))
    await deactivate_member(
        hotel.outsider.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id
    )
    with tenant_context(hotel.tenant_id):
        assert await _reason(memos_api.begin_action(hotel.author, memo_id, send)) == "not_a_member"
    await _setup(hotel, enabled=False)
    with tenant_context(hotel.tenant_id):
        refused = memos_api.begin_action(hotel.author, memo_id, send)
        assert await _reason(refused) == "route_not_configured"


async def test_draft_needs_ready_template_and_fields(hotel: Hotel) -> None:
    """Без флага или без правил шаблона нет; получателей у него автор не выбирает; поля —
    только у него и обязательны; номер карты в тексте маскируется до шифрования."""
    with tenant_context(hotel.tenant_id):
        assert await _reason(memos_api.create_draft(hotel.author, _draft())) == "unknown_template"
    await _setup(hotel, tiers=())
    with tenant_context(hotel.tenant_id):
        assert await _reason(memos_api.create_draft(hotel.author, _draft())) == "unknown_template"
    await _setup(hotel)
    chosen = _draft().model_copy(update={"recipient_ids": (hotel.signer_b.user_id,)})
    plain = draft(hotel).model_copy(update={"deposit": _fields()})
    bare = _draft().model_copy(update={"deposit": None})
    with tenant_context(hotel.tenant_id):
        assert await _reason(memos_api.create_draft(hotel.author, chosen)) == "route_by_template"
        assert await _reason(memos_api.create_draft(hotel.author, plain)) == "not_deposit_template"
        assert await _reason(memos_api.create_draft(hotel.author, bare)) == "required"
        card_text = "Куда вернуть: карта 4111 1111 1111 1111"
        memo_id = await memos_api.create_draft(hotel.author, _draft(body=card_text))
        async with session_scope() as session:
            memo = await session.get(Memo, memo_id)
            assert memo is not None
            assert "4111 1111" not in memo_body(memo) and "1111]" in memo_body(memo)


async def test_decision_rules(hotel: Hotel) -> None:
    """«По инструкции» при 0 % — отказ; решение — не у записки о возврате и не на чужом
    шаге — ERR-MEMO-002; «Отказ» ГМ закрывает записку, к исполнению она не идёт."""
    await _setup(hotel)
    far = await _sent(hotel, _fields(cancel=date(2026, 10, 1)))
    await act(hotel, hotel.signer_a, far, memos_api.SignIntent(revision=1))
    by_rules = memos_api.DecideIntent(decision=Decision.BY_RULES, revision=1)
    with tenant_context(hotel.tenant_id):
        refused = memos_api.begin_action(hotel.boss, far, by_rules)
        assert await _reason(refused) == "nothing_to_retain"
    reject = memos_api.RejectIntent(comment="Заказчик нарушил договор", revision=1)
    assert await act(hotel, hotel.boss, far, reject) is Status.REJECTED

    with tenant_context(hotel.tenant_id):
        plain_id = await memos_api.create_draft(hotel.author, draft(hotel))
    await act(hotel, hotel.author, plain_id, memos_api.SendIntent(), device=hotel.author_device)
    with tenant_context(hotel.tenant_id):
        wrong = memos_api.begin_action(hotel.signer_a, plain_id, by_rules)
        assert await _code(wrong) == memos_api.ERR_MEMO_WRONG_STATE
