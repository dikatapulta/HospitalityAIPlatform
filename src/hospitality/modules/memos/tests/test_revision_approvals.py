"""Утверждающий подтверждает правку, сделанную после его подписи (spec 0095 §5.2, #1957): без него
записка не закрывается и на исполнение не идёт; остальных подписавших заново не спрашивают."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.codec import seal_row
from hospitality.modules.memos.editions import revision_rows
from hospitality.modules.memos.revision_models import MemoRevision
from hospitality.modules.memos.tests.conftest import Hotel, act, configure, sent_memo
from hospitality.modules.memos.tests.revisions import (
    approve,
    assign,
    card,
    edit,
    refusal,
    revise,
    set_up,
    sign,
    waiting,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.modules.memos.tests.test_deposit_refund import TIERS, Decision, _fields, _sent
from hospitality.platform.memo_deposit_config import DepositRefundTemplate
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context

Status = memos_api.MemoStatus
WRONG = memos_api.ERR_MEMO_WRONG_STATE
NOT_FOUND = memos_api.ERR_MEMO_NOT_FOUND


async def test_memo_is_not_closed_without_the_approver(hotel: Hotel) -> None:
    """Утверждает этап 1, правит этап 2: подписали все — а записка ждёт одного нажатия
    утверждающего; этап 2, не утверждающий, подписывает один раз."""
    a, b, boss = hotel.signer_a, hotel.signer_b, hotel.boss
    await set_up(hotel, a)
    device = await _device(a)
    memo_id = await sent_memo(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent())
    saved = await revise(hotel, b, memo_id)
    assert (saved.approver_ids, saved.signed_before) == ([a.user_id], {hotel.author.user_id: 1})
    row = (await waiting(hotel, a))[memo_id]
    [asked] = (await card(hotel, a, memo_id)).approvals
    assert (asked.revision, asked.signed_at, asked.proof_status) == (2, None, None)
    assert row.waiting_since == asked.requested_at
    with tenant_context(hotel.tenant_id):
        assert (await memos_api.memo_participants(a, memo_id)).approver_ids == [a.user_id]

    await sign(hotel, b, memo_id, 2)
    assert await sign(hotel, boss, memo_id, 2) is Status.SIGNING  # подписали все, не закрыта
    assert memo_id not in await waiting(hotel, boss)
    [mine] = await _mine(hotel)
    assert mine.unapproved_ids == [a.user_id]  # автор видит, кого ждут, строкой списка
    with tenant_context(hotel.tenant_id):  # «Напомнить» автора — утверждающему, и не о подписи
        reminded = await memos_api.remind(hotel.author, memo_id)
    assert reminded.user_ids == reminded.approver_ids == [a.user_id]

    begin = memos_api.begin_revision_approval
    assert await refusal(hotel, begin(a, memo_id, 1)) == (WRONG, "outdated")
    assert await refusal(hotel, begin(boss, memo_id, 2)) == (WRONG, None)
    assert await refusal(hotel, begin(hotel.outsider, memo_id, 2)) == (NOT_FOUND, None)
    assert await approve(hotel, a, memo_id, 2, device=device) is Status.APPROVED
    assert await refusal(hotel, begin(a, memo_id, 2)) == (WRONG, None)  # второй раз — нечего

    done = await card(hotel, hotel.author, memo_id)
    [given] = done.approvals
    assert (given.proof_status, given.signed_at is not None) == (ProofStatus.VERIFIED, True)
    assert done.decided_at is not None and memo_id not in await waiting(hotel, a)
    assert done.unapproved_ids == [] and (await _mine(hotel))[0].unapproved_ids == []
    first = next(r for r in done.signatures if r.user_id == a.user_id)
    assert first.revision == 1  # его прежняя подпись осталась под своей редакцией
    # Подтверждённое база не меняет; редакцию подправили у другой строки — назовёт карточка.
    with tenant_context(hotel.tenant_id), pytest.raises(DBAPIError, match="immutable"):
        async with session_scope() as session:
            await session.execute(text("UPDATE memo_revision_approvals SET revision = 1"))


async def _mine(hotel: Hotel) -> list[memos_api.MemoSummary]:
    with tenant_context(hotel.tenant_id):
        return await memos_api.list_memos(hotel.author, memos_api.MemoBox.MINE)


async def test_changed_text_breaks_the_approval_given_by_password(hotel: Hotel) -> None:
    """Подтвердил паролем — к тексту привязывает запечатанный предмет (sec#35): редакцию подправили
    в базе — «не сходится» и у него."""
    a, b = hotel.signer_a, hotel.signer_b
    await set_up(hotel, a)
    memo_id = await sent_memo(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent())
    await revise(hotel, b, memo_id)
    await approve(hotel, a, memo_id, 2)
    [given] = (await card(hotel, a, memo_id)).approvals
    assert given.proof_status is ProofStatus.PASSWORD_ONLY
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            [row] = (await revision_rows(session, [memo_id]))[memo_id]
            table = MemoRevision.__tablename__
            row.body_ciphertext = seal_row(
                row.tenant_id, table, row.id, "body_ciphertext", "Подменённый текст"
            )
    [given] = (await card(hotel, a, memo_id)).approvals
    assert given.proof_status is ProofStatus.MISMATCH


async def test_signature_on_the_next_step_confirms_the_edit(hotel: Hotel) -> None:
    """Утверждающий стоит и на «Проверке», и на «Решении»: решил по исправленной редакции — второй
    раз её не подтверждает, и записка уходит на исполнение."""
    a, b = hotel.signer_a, hotel.signer_b
    template = DepositRefundTemplate(
        tiers=TIERS,
        check_ids=(a.user_id, b.user_id),
        decider_id=a.user_id,
        execute_ids=(b.user_id,),
    )
    await configure(
        hotel.tenant_id,
        memo_deposit_refund_enabled=True,
        memo_deposit_refund=template,
        memo_approver_ids=[a.user_id],
    )
    memo_id = await _sent(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=1))
    saved = await revise(hotel, b, memo_id, edit(deposit=_fields()))
    assert saved.approver_ids == [a.user_id]
    await sign(hotel, b, memo_id, 2)
    decide = memos_api.DecideIntent(decision=Decision.NO_RETENTION, revision=2)
    await act(hotel, a, memo_id, decide)
    shown = await card(hotel, hotel.author, memo_id)
    assert (shown.current_stage, shown.approvals) == (3, [])
    assert memo_id in await waiting(hotel, b)


async def test_next_revision_moves_the_request_and_own_edit_answers_it(hotel: Hotel) -> None:
    """Правок несколько — подтверждают последнюю; пока идёт цепочка, подтверждать рано; правка
    самим утверждающим — его подтверждение; снятый с настройки всё равно должен ответить."""
    a, b = hotel.signer_a, hotel.signer_b
    await set_up(hotel, a, hotel.author)
    memo_id = await sent_memo(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent())
    saved = await revise(hotel, b, memo_id)
    assert set(saved.approver_ids) == {a.user_id, hotel.author.user_id}  # автор подписал отправкой
    await set_up(hotel, hotel.author)
    await assign(hotel, b, memo_id, hotel.senior, hotel.author)
    assert memo_id not in await waiting(hotel, a)
    call = memos_api.begin_revision_approval(a, memo_id, 2)
    assert await refusal(hotel, call) == (WRONG, None)
    first = await revise(hotel, hotel.senior, memo_id, edit(2, body="Правка старшего"))
    assert first.approver_ids == []  # цепочка ещё идёт
    last = await revise(hotel, hotel.author, memo_id, edit(3, body="Правка автора"))
    assert last.approver_ids == [a.user_id]
    assert [(r.user_id, r.revision) for r in (await card(hotel, a, memo_id)).approvals] == [
        (a.user_id, 4)
    ]
    await approve(hotel, a, memo_id, 4)
    await sign(hotel, b, memo_id, 4)
    assert await sign(hotel, hotel.boss, memo_id, 4) is Status.APPROVED


async def test_approver_who_has_not_signed_signs_once(hotel: Hotel) -> None:
    """Правят до подписи утверждающего — он подписывает новую редакцию сам, отдельного
    подтверждения нет; без настройки — никого."""
    await set_up(hotel, hotel.boss)
    memo_id = await sent_memo(hotel)
    assert (await revise(hotel, hotel.signer_a, memo_id)).approver_ids == []
    for signer in (hotel.signer_a, hotel.signer_b):
        await sign(hotel, signer, memo_id, 2)
    assert await sign(hotel, hotel.boss, memo_id, 2) is Status.APPROVED
    assert (await card(hotel, hotel.author, memo_id)).approvals == []


async def test_deposit_refund_waits_before_execution(hotel: Hotel) -> None:
    """У «Возврата депозита» исполнение — сам шаг маршрута: решение есть, а исполнителю записка
    придёт после подтверждения утверждающего."""
    a, b, boss = hotel.signer_a, hotel.signer_b, hotel.boss
    template = DepositRefundTemplate(
        tiers=TIERS,
        check_ids=(a.user_id, b.user_id),
        decider_id=boss.user_id,
        execute_ids=(b.user_id,),
    )
    await configure(
        hotel.tenant_id,
        memo_deposit_refund_enabled=True,
        memo_deposit_refund=template,
        memo_approver_ids=[a.user_id],
    )
    memo_id = await _sent(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=1))
    await revise(hotel, b, memo_id, edit(deposit=_fields()))
    await sign(hotel, b, memo_id, 2)
    assert (await card(hotel, hotel.author, memo_id)).current_stage == 2  # решать можно
    decide = memos_api.DecideIntent(decision=Decision.NO_RETENTION, revision=2)
    await act(hotel, boss, memo_id, decide)
    assert (await card(hotel, hotel.author, memo_id)).current_stage == 2
    assert memo_id not in await waiting(hotel, b)
    assert await approve(hotel, a, memo_id, 2) is Status.SIGNING
    assert memo_id in await waiting(hotel, b)
    assert await sign(hotel, b, memo_id, 2) is Status.APPROVED
