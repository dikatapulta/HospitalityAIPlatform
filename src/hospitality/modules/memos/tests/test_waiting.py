"""С какого времени запись ждёт (spec 0077 §14.1, #1381): этап — с прихода на него, вопрос —
с вопроса; по этому времени кабинет ставит «Ждут меня» старыми сверху."""

from __future__ import annotations

import uuid
from datetime import datetime

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import STROKES, Hotel, act, sent_memo, stage_of
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.tenancy import tenant_context

WAITING = memos_api.MemoBox.WAITING
SIGN = memos_api.SignIntent()


async def _since(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> datetime | None:
    """`waiting_since` записи во вкладке «Ждут меня» этого сотрудника."""
    with tenant_context(hotel.tenant_id):
        rows = await memos_api.list_memos(staff, WAITING)
    return next(row.waiting_since for row in rows if row.id == memo_id)


async def _card(hotel: Hotel, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(hotel.author, memo_id)


def _signed_at(card: memos_api.MemoCard, staff: StaffContext) -> datetime:
    row = next(
        row
        for row in card.signatures
        if row.user_id == staff.user_id and row.role is memos_api.SignatureRole.SIGNER
    )
    assert row.signed_at is not None
    return row.signed_at


async def test_first_stage_waits_since_sending(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel)
    card = await _card(hotel, memo_id)
    assert card.sent_at is not None
    assert await _since(hotel, hotel.signer_a, memo_id) == card.sent_at
    assert card.waiting_since == card.sent_at  # карточка говорит то же, что строка


async def test_next_stage_waits_since_the_last_signature_before_it(hotel: Hotel) -> None:
    """Двое на этапе 1: этап 3 ждёт с поздней из двух подписей, а не с отправки."""
    await stage_of(hotel, hotel.senior, 1)
    with tenant_context(hotel.tenant_id):
        await memos_api.set_signature_sample(hotel.senior, STROKES)
    memo_id = await sent_memo(hotel, signers=(hotel.signer_a, hotel.senior, hotel.boss))
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    await act(hotel, hotel.senior, memo_id, SIGN)
    card = await _card(hotel, memo_id)
    first, second = _signed_at(card, hotel.signer_a), _signed_at(card, hotel.senior)
    assert first <= second
    assert await _since(hotel, hotel.boss, memo_id) == second


async def test_question_waits_since_asked_and_answer_restores_stage_age(hotel: Hotel) -> None:
    """Вопрос ждёт автора с вопроса; после ответа подписант видит прежний возраст этапа."""
    memo_id = await sent_memo(hotel)
    text = memos_api.MemoText(text="Какой поставщик?")
    with tenant_context(hotel.tenant_id):
        await memos_api.ask_question(hotel.signer_a, memo_id, text)
    card = await _card(hotel, memo_id)
    assert await _since(hotel, hotel.author, memo_id) == card.questions[0].asked_at
    with tenant_context(hotel.tenant_id):
        await memos_api.answer_question(hotel.author, memo_id, memos_api.MemoText(text="Тот же"))
    card = await _card(hotel, memo_id)
    assert await _since(hotel, hotel.signer_a, memo_id) == card.sent_at


async def test_closed_memo_does_not_wait(hotel: Hotel) -> None:
    memo_id = await sent_memo(hotel, signers=(hotel.signer_a,))
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    card = await _card(hotel, memo_id)
    assert card.status is memos_api.MemoStatus.APPROVED and card.waiting_since is None
