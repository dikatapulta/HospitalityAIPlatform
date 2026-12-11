"""Редакции записки о возврате депозита (spec 0095 §5, §10; PR 3 серии #1397) с поправкой слова
основателя 10.12: доработку поручают нескольким, правит один (замок), остальные пишут примечания.

Подпись остаётся при своей редакции и сходится с ней; подмена прежней редакции в базе ломает
и подписи последующих; поручение, замок, «Отпустить», «Забрать», отзыв; после решения редакций
нет. Проверка архива формата 7 — `staff_portal/tests/test_memos_archive_revisions.py`.
"""

from __future__ import annotations

import uuid
from datetime import date

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.codec import seal_memo
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.tests.conftest import IP, Hotel, act, sent_memo
from hospitality.modules.memos.tests.test_acknowledgements import _device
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


def _task(
    *people: StaffContext, note: str = "Уточните номер договора"
) -> memos_api.RevisionAssignment:
    return memos_api.RevisionAssignment(assignee_ids=tuple(s.user_id for s in people), note=note)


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
    await act(hotel, a, memo_id, memos_api.SignIntent(), device=keys[a.user_id])

    later = _fields(cancel=date(2026, 12, 17))  # за 3 дня — удержать 100 %
    saved = await revise(hotel, b, memo_id, base=1, fields=later, device=keys[b.user_id])
    assert (saved.number, saved.assigned_by_id) == (2, None)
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

    await act(hotel, b, memo_id, memos_api.SignIntent(), device=keys[b.user_id])
    decide = memos_api.DecideIntent(decision=Decision.BY_RULES)
    await act(hotel, boss, memo_id, decide, device=keys[boss.user_id])
    with tenant_context(hotel.tenant_id):  # после решения ГМ редакций нет (§5)
        late = memos_api.begin_revision(
            a, memo_id, memos_api.RevisionDraft(base_revision=2, body="Иначе", deposit=later)
        )
        assert await _code(late) == WRONG
        assert await _code(memos_api.assign_revision(a, memo_id, _task(b))) == WRONG
    done = await act(hotel, a, memo_id, memos_api.SignIntent(), device=keys[a.user_id])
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


async def test_assigned_to_several_one_edits_others_write_notes(hotel: Hotel) -> None:
    """«Поручить доработку» двоим: записка стоит, оба видят её с поручения и держат в «Ждут
    меня»; правит взявший, второй — примечания; сдача — редакция 2 «по поручению», записка
    снова на подписи у того же шага, исполнители видят её и дальше."""
    await _setup(hotel)
    a, b, out = hotel.signer_a, hotel.signer_b, hotel.outsider
    memo_id = await _sent(hotel)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.get_memo(out, memo_id)) == memos_api.ERR_MEMO_NOT_FOUND
        assigned = await memos_api.assign_revision(a, memo_id, _task(b, out))
        assert set(assigned) == {b.user_id, out.user_id}
        assert await _code(memos_api.begin_action(a, memo_id, memos_api.SignIntent())) == WRONG

    card = await _card(hotel, out, memo_id)
    assert card.status is Status.REVISING and card.revision_task is not None
    assert card.revision_task.note == "Уточните номер договора"
    assert set(card.revision_task.assignee_ids) == {b.user_id, out.user_id}
    assert card.waiting_since == card.revision_task.assigned_at
    assert memo_id in await _box(hotel, out, Box.WAITING)
    assert memo_id not in await _box(hotel, a, Box.WAITING)

    with tenant_context(hotel.tenant_id):
        await memos_api.take_revision(out, memo_id)
        await memos_api.take_revision(out, memo_id)  # повтор своим — без изменений
        assert await _code(memos_api.take_revision(b, memo_id)) == WRONG
        note = memos_api.RevisionNoteInput(text="Номер договора — в папке банкетов")
        assert set(await memos_api.add_revision_note(b, memo_id, note)) == {a.user_id, out.user_id}
        assert await _code(memos_api.add_revision_note(hotel.author, memo_id, note)) == WRONG
    assert await _code(revise(hotel, b, memo_id, base=1)) == WRONG

    saved = await revise(hotel, out, memo_id, base=1)
    assert (saved.number, saved.assigned_by_id) == (2, a.user_id)
    card = await _card(hotel, a, memo_id)
    assert (card.status, card.current_stage, card.revision_task) == (Status.SIGNING, 1, None)
    edited = card.revisions[1]
    assert (edited.editor_id, edited.assigned_by_id, edited.note) == (
        out.user_id,
        a.user_id,
        "Уточните номер договора",
    )
    assert edited.proof_status is ProofStatus.PASSWORD_ONLY
    assert [(n.author_id, n.text) for n in card.revision_notes] == [
        (b.user_id, "Номер договора — в папке банкетов")
    ]
    assert memo_id not in await _box(hotel, out, Box.WAITING)
    assert memo_id in await _box(hotel, out, Box.ALL)
    assert (await _card(hotel, out, memo_id)).revision == 2
    assert await act(hotel, a, memo_id, memos_api.SignIntent()) is Status.SIGNING


async def test_release_recall_and_withdraw_close_the_task(hotel: Hotel) -> None:
    """«Отпустить» снимает замок без редакции; «Забрать» — только поручивший, и чужой замок
    тоже; автор отзывает записку и на доработке — поручение закрыто."""
    await _setup(hotel)
    a, b = hotel.signer_a, hotel.signer_b
    memo_id = await _sent(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b))
        await memos_api.take_revision(b, memo_id)
        assert await _code(memos_api.release_revision(hotel.author, memo_id)) == WRONG
        await memos_api.release_revision(b, memo_id)
    task = (await _card(hotel, a, memo_id)).revision_task
    assert task is not None and task.editor_id is None
    with tenant_context(hotel.tenant_id):
        await memos_api.take_revision(b, memo_id)
        assert await _code(memos_api.recall_revision(b, memo_id)) == WRONG
        assert await memos_api.recall_revision(a, memo_id) == [b.user_id]
        assert await _code(memos_api.take_revision(b, memo_id)) == WRONG
    card = await _card(hotel, a, memo_id)
    assert (card.status, card.revision_task, card.revision) == (Status.SIGNING, None, 1)

    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b))
        await memos_api.withdraw(hotel.author, memo_id)
    assert (await _card(hotel, b, memo_id)).status is Status.WITHDRAWN
    assert memo_id not in await _box(hotel, b, Box.WAITING)


async def test_refusals(hotel: Hotel) -> None:
    """Себе и ушедшему не поручают; открыта не последняя редакция — ERR-MEMO-002; без
    изменений — `unchanged`; до своего шага — ERR-MEMO-001; обычной записке — ERR-MEMO-002."""
    await _setup(hotel)
    a = hotel.signer_a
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
