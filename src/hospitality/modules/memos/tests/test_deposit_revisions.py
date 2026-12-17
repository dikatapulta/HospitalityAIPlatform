"""Редакции записки о возврате депозита (spec 0095 §5, §10; PR 3 и 3б серии #1397) со словом
основателя 11.12: доработку поручают цепочкой, правит тот, чья очередь, остальные пишут примечания.

Подпись остаётся при своей редакции и сходится с ней; подмена прежней редакции в базе ломает
и подписи последующих; поручение цепочкой, ход очереди, «Пропустить», «Забрать», отзыв; после
решения редакций нет. Проверка архива формата 7 —
`staff_portal/tests/test_memos_archive_revisions.py`.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from pydantic import ValidationError

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.codec import seal_memo
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.tests.conftest import IP, Hotel, act, configure, sent_memo
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.modules.memos.tests.test_deposit_refund import (
    TIERS,
    Decision,
    Status,
    _card,
    _code,
    _draft,
    _fields,
    _reason,
    _sent,
    _setup,
)
from hospitality.platform.memo_deposit_config import DepositRefundTemplate
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_staff_auth import PASSWORD

Box = memos_api.MemoBox
WRONG = memos_api.ERR_MEMO_WRONG_STATE
EDITED = "Заказчик: ТОО «Банкет», договор № 7. Куда вернуть: на счёт заказчика."


async def revise(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    *,
    base: int,
    body: str = EDITED,
    fields: memos_api.DepositFields | None = None,
    device: SoftAuthenticator | None = None,
) -> memos_api.RevisionSaved:
    """Окно подтверждения новой редакции целиком — ключом, если он дан, иначе паролем."""
    revision = memos_api.RevisionDraft(base_revision=base, body=body, deposit=fields or _fields())
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_revision(staff, memo_id, revision)
        answer: memos_api.PasskeyAnswer | memos_api.PasswordAnswer
        if device is not None:
            answer = memos_api.PasskeyAnswer(
                challenge_id=request.challenge_id, credential_json=device.sign(request.options_json)
            )
        else:
            answer = memos_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
            )
        return await memos_api.complete_revision(staff, memo_id, revision, answer)


def _task(*people: StaffContext) -> memos_api.RevisionAssignment:
    """Цепочка в порядке `people`; задание каждому — «Часть {n}»."""
    return memos_api.RevisionAssignment(
        steps=tuple(
            memos_api.RevisionStepInput(user_id=staff.user_id, note=f"Часть {n}")
            for n, staff in enumerate(people, start=1)
        )
    )


async def _box(hotel: Hotel, staff: StaffContext, box: Box) -> set[uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        return {row.id for row in await memos_api.list_memos(staff, box)}


async def test_signature_stays_with_its_revision_and_the_chain_holds(hotel: Hotel) -> None:
    """Проверяющий A подписал редакцию 1, проверяющий B правит сам — редакция 2: подпись A
    остаётся при редакции 1 и сходится, следующие подписывают редакцию 2; подписавшим раньше —
    пуш; после решения редакций нет. Подмена редакции 1 в базе ломает и подписи редакции 2."""
    a, b, boss = hotel.signer_a, hotel.signer_b, hotel.boss
    await _setup(hotel, check=(a, b))
    keys = {staff.user_id: await _device(staff) for staff in (a, b, boss)}
    memo_id = await _sent(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=1), device=keys[a.user_id])

    later = _fields(cancel=date(2026, 12, 17))  # за 3 дня — удержать 100 %
    saved = await revise(hotel, b, memo_id, base=1, fields=later, device=keys[b.user_id])
    assert (saved.number, saved.handed_to_id, saved.submitted_to_id) == (2, None, None)
    assert set(saved.signed_before_ids) == {hotel.author.user_id, a.user_id}

    card = await _card(hotel, hotel.author, memo_id)
    assert (card.status, card.current_stage, card.revision, card.body) == (
        Status.SIGNING,
        1,
        2,
        EDITED,
    )
    assert card.deposit is not None and card.deposit.calc.percent == 100
    assert [(r.number, r.editor_id) for r in card.revisions] == [
        (1, hotel.author.user_id),
        (2, b.user_id),
    ]
    assert card.revisions[0].body == "Заказчик: ТОО «Банкет»"
    assert card.revisions[1].proof_status is ProofStatus.VERIFIED and card.content_intact
    first = next(row for row in card.signatures if row.user_id == a.user_id and row.stage == 1)
    assert (first.revision, first.proof_status) == (1, ProofStatus.VERIFIED)

    await act(hotel, b, memo_id, memos_api.SignIntent(revision=2), device=keys[b.user_id])
    decide = memos_api.DecideIntent(decision=Decision.BY_RULES, revision=2)
    await act(hotel, boss, memo_id, decide, device=keys[boss.user_id])
    with tenant_context(hotel.tenant_id):  # после решения ГМ редакций нет (§5)
        late = memos_api.begin_revision(
            a, memo_id, memos_api.RevisionDraft(base_revision=2, body="Иначе", deposit=later)
        )
        assert await _code(late) == WRONG
        assert await _code(memos_api.assign_revision(a, memo_id, _task(b))) == WRONG
    done = await act(hotel, a, memo_id, memos_api.SignIntent(revision=2), device=keys[a.user_id])
    assert done is Status.APPROVED

    card = await _card(hotel, hotel.author, memo_id)
    revisions = {(row.user_id, row.stage): row.revision for row in card.signatures}
    assert revisions == {
        (hotel.author.user_id, None): 1,
        (a.user_id, 1): 1,
        (b.user_id, 1): 2,
        (boss.user_id, 2): 2,
        (a.user_id, 3): 2,
    }
    assert {row.proof_status for row in card.signatures} == {ProofStatus.VERIFIED}

    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get(Memo, memo_id)
            assert memo is not None
            memo.body_ciphertext = seal_memo(memo, "body_ciphertext", "Подменённый текст")
    card = await _card(hotel, hotel.author, memo_id)
    assert card.content_intact is False
    assert {row.proof_status for row in card.signatures} == {ProofStatus.MISMATCH}
    assert card.revisions[1].proof_status is ProofStatus.MISMATCH


async def test_chain_hands_on_and_the_last_submits(hotel: Hotel) -> None:
    """Слово основателя 11.12: поручение цепочкой двоим — правит только тот, чья очередь, и он
    один держит записку в «Ждут меня»; второй видит цепочку с заданиями и пишет примечания.
    «Готово — передать дальше» — редакция 2 и очередь у второго; открывший редакцию до неё —
    ERR-MEMO-002; «Сдать доработку» последним — редакция 3, записка снова на подписи."""
    await _setup(hotel)
    a, b, out = hotel.signer_a, hotel.signer_b, hotel.outsider
    memo_id = await _sent(hotel)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.get_memo(out, memo_id)) == memos_api.ERR_MEMO_NOT_FOUND
        assert await memos_api.assign_revision(a, memo_id, _task(b, out)) == b.user_id
        signing = memos_api.begin_action(a, memo_id, memos_api.SignIntent(revision=1))
        assert await _code(signing) == WRONG

    task = (await _card(hotel, out, memo_id)).revision_task
    assert task is not None and task.editor_id == b.user_id
    assert [(s.user_id, s.position, s.note, s.done_at) for s in task.steps] == [
        (b.user_id, 1, "Часть 1", None),
        (out.user_id, 2, "Часть 2", None),
    ]
    assert (await _card(hotel, b, memo_id)).waiting_since == task.turn_since
    assert memo_id in await _box(hotel, b, Box.WAITING)
    assert memo_id not in await _box(hotel, out, Box.WAITING)
    assert memo_id in await _box(hotel, out, Box.ALL)
    assert memo_id not in await _box(hotel, a, Box.WAITING)

    assert await _code(revise(hotel, out, memo_id, base=1)) == WRONG  # не его очередь
    with tenant_context(hotel.tenant_id):
        note = memos_api.RevisionNoteInput(text="Номер договора — в папке банкетов")
        assert set(await memos_api.add_revision_note(out, memo_id, note)) == {a.user_id, b.user_id}
        assert await _code(memos_api.add_revision_note(hotel.author, memo_id, note)) == WRONG

    handed = await revise(hotel, b, memo_id, base=1)
    assert (handed.number, handed.handed_to_id, handed.submitted_to_id) == (2, out.user_id, None)
    assert handed.signed_before_ids == [hotel.author.user_id]
    card = await _card(hotel, out, memo_id)
    assert card.status is Status.REVISING and card.revision_task is not None
    assert card.revision_task.editor_id == out.user_id
    first = card.revision_task.steps[0]
    assert first.done_at is not None and first.revision == 2
    assert card.waiting_since == card.revision_task.turn_since == first.done_at
    assert memo_id in await _box(hotel, out, Box.WAITING)
    assert memo_id not in await _box(hotel, b, Box.WAITING)
    assert await _code(revise(hotel, out, memo_id, base=1, body="Иначе")) == WRONG

    done = await revise(hotel, out, memo_id, base=2, body=f"{EDITED} Сумма сверена.")
    assert (done.number, done.handed_to_id, done.submitted_to_id) == (3, None, a.user_id)
    card = await _card(hotel, a, memo_id)
    assert (card.status, card.current_stage, card.revision_task) == (Status.SIGNING, 1, None)
    assert [(r.editor_id, r.assigned_by_id, r.note) for r in card.revisions[1:]] == [
        (b.user_id, a.user_id, "Часть 1"),
        (out.user_id, a.user_id, "Часть 2"),
    ]
    assert {r.proof_status for r in card.revisions[1:]} == {ProofStatus.PASSWORD_ONLY}
    assert card.content_intact
    assert [(n.author_id, n.text) for n in card.revision_notes] == [
        (out.user_id, "Номер договора — в папке банкетов")
    ]
    assert memo_id not in await _box(hotel, out, Box.WAITING)
    assert memo_id in await _box(hotel, b, Box.ALL)
    assert await act(hotel, a, memo_id, memos_api.SignIntent(revision=3)) is Status.SIGNING


async def test_skip_recall_and_withdraw(hotel: Hotel) -> None:
    """«Пропустить» — только поручивший: очередь у следующего, пропуск последнего — как «Сдать»
    без правок; «Забрать» — в любой момент, только поручивший; автор отзывает записку и на
    доработке — цепочка закрыта."""
    await _setup(hotel)
    a, b, out = hotel.signer_a, hotel.signer_b, hotel.outsider
    memo_id = await _sent(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b, out))
        assert await _code(memos_api.skip_revision(b, memo_id)) == WRONG
        assert await _code(memos_api.skip_revision(hotel.author, memo_id)) == WRONG
        assert await memos_api.skip_revision(a, memo_id) == out.user_id
    task = (await _card(hotel, a, memo_id)).revision_task
    assert task is not None and task.editor_id == out.user_id
    assert (task.steps[0].done_at is not None, task.steps[0].revision) == (True, None)
    assert await _code(revise(hotel, b, memo_id, base=1)) == WRONG
    with tenant_context(hotel.tenant_id):
        assert await memos_api.skip_revision(a, memo_id) is None
    card = await _card(hotel, a, memo_id)
    assert (card.status, card.revision_task, card.revision) == (Status.SIGNING, None, 1)

    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b, out))
        assert await _code(memos_api.recall_revision(b, memo_id)) == WRONG
        assert await memos_api.recall_revision(a, memo_id) == b.user_id
        assert await _code(memos_api.skip_revision(a, memo_id)) == WRONG
    card = await _card(hotel, a, memo_id)
    assert (card.status, card.revision_task, card.revision) == (Status.SIGNING, None, 1)

    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b))
        await memos_api.withdraw(hotel.author, memo_id)
    assert (await _card(hotel, b, memo_id)).status is Status.WITHDRAWN
    assert memo_id not in await _box(hotel, b, Box.WAITING)


async def test_refusals(hotel: Hotel) -> None:
    """Себе, ушедшему и одному дважды не поручают; открыта не последняя редакция —
    ERR-MEMO-002; без изменений — `unchanged`; до своего шага — ERR-MEMO-001; обычной записке —
    ERR-MEMO-002."""
    await _setup(hotel)
    a = hotel.signer_a
    with pytest.raises(ValidationError):
        _task(hotel.signer_b, hotel.signer_b)
    memo_id = await _sent(hotel)
    await deactivate_member(
        hotel.outsider.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id
    )
    with tenant_context(hotel.tenant_id):
        assert await _reason(memos_api.assign_revision(a, memo_id, _task(a))) == "self_assigned"
        gone = memos_api.assign_revision(a, memo_id, _task(hotel.outsider))
        assert await _reason(gone) == "not_a_member"
        early = memos_api.assign_revision(hotel.boss, memo_id, _task(hotel.signer_b))
        assert await _code(early) == memos_api.ERR_MEMO_NOT_FOUND
    assert (await revise(hotel, a, memo_id, base=1)).number == 2
    assert await _code(revise(hotel, a, memo_id, base=1, body="Другой текст")) == WRONG
    assert await _reason(revise(hotel, a, memo_id, base=2)) == "unchanged"

    plain = await sent_memo(hotel, signers=(a,))
    with tenant_context(hotel.tenant_id):
        refused = memos_api.assign_revision(a, plain, _task(hotel.signer_b))
        assert await _code(refused) == WRONG


async def test_plain_memo_has_no_revisions(hotel: Hotel) -> None:
    """Обычная записка редакций не знает: подписи несут редакцию 1, карточка — без списка."""
    memo_id = await sent_memo(hotel, signers=(hotel.signer_a,))
    await act(hotel, hotel.signer_a, memo_id, memos_api.SignIntent())
    card = await _card(hotel, hotel.author, memo_id)
    assert (card.revision, card.revisions, card.revision_notes) == (1, [], [])
    assert {row.revision for row in card.signatures} == {1} and card.content_intact


async def test_task_texts_masked_and_hidden_from_acknowledger(hotel: Hotel) -> None:
    """Номер карты в «Что исправить» и примечаниях маскируется до шифрования, как в тексте
    записки (NG-3, later pr1411-revision-notes-card-mask); ознакомляемый видит, кто правил
    и по чьему поручению, а «Что исправить» — нет: это переписка доработки, как вопросы
    (later pr1411-ack-sees-revision-note)."""
    a, b, boss = hotel.signer_a, hotel.signer_b, hotel.boss
    template = DepositRefundTemplate(
        tiers=TIERS, check_ids=(a.user_id,), decider_id=boss.user_id, execute_ids=(a.user_id,)
    )
    await configure(
        hotel.tenant_id,
        memo_deposit_refund_enabled=True,
        memo_deposit_refund=template,
        memo_acknowledgements_enabled=True,
    )
    draft = _draft().model_copy(update={"ack_user_ids": (hotel.senior.user_id,)})
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft)
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    card_number = "4111 1111 1111 1111"
    task = memos_api.RevisionAssignment(
        steps=(memos_api.RevisionStepInput(user_id=b.user_id, note=f"Карта {card_number}"),)
    )
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, task)
        note = memos_api.RevisionNoteInput(text=f"Заказчик продиктовал {card_number}")
        await memos_api.add_revision_note(b, memo_id, note)
    card = await _card(hotel, a, memo_id)
    assert card.revision_task is not None
    texts = [card.revision_task.steps[0].note, card.revision_notes[0].text]
    assert all(card_number not in text and "1111]" in text for text in texts)

    await revise(hotel, b, memo_id, base=1)
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=2))
    decide = memos_api.DecideIntent(decision=Decision.NO_RETENTION, revision=2)
    await act(hotel, boss, memo_id, decide)
    assert await act(hotel, a, memo_id, memos_api.SignIntent(revision=2)) is Status.APPROVED
    seen = (await _card(hotel, hotel.senior, memo_id)).revisions[1]
    assert (seen.editor_id, seen.assigned_by_id, seen.note) == (b.user_id, a.user_id, None)
    own = (await _card(hotel, a, memo_id)).revisions[1]
    assert own.note is not None and "1111]" in own.note
