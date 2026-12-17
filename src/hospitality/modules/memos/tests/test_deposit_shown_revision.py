"""Записка о возврате депозита: ответ получателя — на показанную ему редакцию (spec 0095 §5,
sec#45). Подпись, решение ГМ, «На переделку» и «Отказ» несут номер редакции с карточки; с тех
пор появилась новая — ERR-MEMO-002 с причиной `outdated`, и в начале подтверждения, и в его
конце; строка листа не меняется.
"""

from __future__ import annotations

from datetime import date

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import IP, Hotel, act
from hospitality.modules.memos.tests.test_deposit_refund import (
    Decision,
    Status,
    _card,
    _code,
    _fields,
    _reason,
    _sent,
    _setup,
)
from hospitality.modules.memos.tests.test_deposit_revisions import _task, revise
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import PASSWORD

LATER = _fields(cancel=date(2026, 12, 17))  # за 3 дня — удержать 100 %


async def test_reviewer_cannot_confirm_a_revision_they_did_not_see(hotel: Hotel) -> None:
    """Два проверяющих: A открыл редакцию 1 и начал «Подписать», B сохранил редакцию 2 —
    завершение A и новое начало с номером 1 или без номера отказаны; с номером 2 — подпись
    под редакцией 2."""
    a, b = hotel.signer_a, hotel.signer_b
    await _setup(hotel, check=(a, b))
    memo_id = await _sent(hotel)
    seen = memos_api.SignIntent(revision=1)
    with tenant_context(hotel.tenant_id):
        started = await memos_api.begin_action(a, memo_id, seen)

    assert (await revise(hotel, b, memo_id, base=1, fields=LATER)).number == 2

    answer = memos_api.PasswordAnswer(
        challenge_id=started.challenge_id, password=PASSWORD, client_ip=IP
    )
    with tenant_context(hotel.tenant_id):
        late = memos_api.complete_action(a, memo_id, seen, answer)
        assert await _reason(late) == "outdated"
        assert await _code(memos_api.begin_action(a, memo_id, seen)) == (
            memos_api.ERR_MEMO_WRONG_STATE
        )
        assert await _reason(memos_api.begin_action(a, memo_id, memos_api.SignIntent())) == (
            "outdated"
        )
    row = next(r for r in (await _card(hotel, a, memo_id)).signatures if r.user_id == a.user_id)
    assert (row.response, row.revision) == (None, 1)

    assert await act(hotel, a, memo_id, memos_api.SignIntent(revision=2)) is Status.SIGNING
    row = next(r for r in (await _card(hotel, a, memo_id)).signatures if r.user_id == a.user_id)
    assert (row.response, row.revision) == (memos_api.SignatureResponse.SIGNED, 2)


async def test_decider_cannot_answer_from_a_page_before_the_revision(hotel: Hotel) -> None:
    """ГМ поручил доработку автору со страницы редакции 1, автор сдал редакцию 2: «Решить»,
    «На переделку» и «Отказ» с номером 1 отказаны, решение с номером 2 ложится на редакцию 2."""
    boss = hotel.boss
    await _setup(hotel)
    memo_id = await _sent(hotel)
    await act(hotel, hotel.signer_a, memo_id, memos_api.SignIntent(revision=1))
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(boss, memo_id, _task(hotel.author))
    submitted = await revise(hotel, hotel.author, memo_id, base=1, fields=LATER)
    assert (submitted.number, submitted.submitted_to_id) == (2, boss.user_id)

    old_page = (
        memos_api.DecideIntent(decision=Decision.BY_RULES, revision=1),
        memos_api.ReturnIntent(comment="Пересчитайте", revision=1),
        memos_api.RejectIntent(comment="Нет оснований", revision=1),
    )
    with tenant_context(hotel.tenant_id):
        for intent in old_page:
            assert await _reason(memos_api.begin_action(boss, memo_id, intent)) == "outdated"

    decide = memos_api.DecideIntent(decision=Decision.BY_RULES, revision=2)
    assert await act(hotel, boss, memo_id, decide) is Status.SIGNING
    card = await _card(hotel, hotel.author, memo_id)
    decided = next(r for r in card.signatures if r.user_id == boss.user_id)
    assert (decided.decision, decided.revision) == (Decision.BY_RULES, 2)
    assert card.deposit is not None and card.deposit.calc.percent == 100
