"""Доработка у любой служебной записки (spec 0095 §5.2, #1957): путь основателя целиком, ответ на
устаревшую карточку, отказы, что вправе менять записки со своим порядком, закупка бюджета.

Утверждающий — `test_revision_approvals.py`, файлы редакций — `test_revision_files.py`, архив —
`staff_portal/tests/test_memos_archive_editions.py`."""

from __future__ import annotations

import hashlib
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import banquet, payment, payout
from hospitality.modules.memos.tests.conftest import (
    BODY,
    TITLE,
    Hotel,
    act,
    configure,
    sent_memo,
)
from hospitality.modules.memos.tests.revisions import (
    EDITED,
    NEW_PDF,
    PDF,
    assign,
    card,
    edit,
    refusal,
    revise,
    sent_with_file,
    set_up,
    sign,
    stage_file,
    waiting,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.platform.memo_routes_config import MemoRouteKind
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Status = memos_api.MemoStatus
WRONG = memos_api.ERR_MEMO_WRONG_STATE
NOT_FOUND = memos_api.ERR_MEMO_NOT_FOUND
INVALID = "ERR-PLATFORM-002"


async def test_founder_path_signatures_stay_and_the_memo_goes_on(hotel: Hotel) -> None:
    """Этап 2 поручил автору, тот сдал с новым счётом — записка у поручившего на том же этапе, он
    подписал, она пошла дальше; подпись этапа 1 осталась под редакцией 1 и сходится."""
    await set_up(hotel)
    a, b, boss = hotel.signer_a, hotel.signer_b, hotel.boss
    keys = {staff.user_id: await _device(staff) for staff in (a, b, boss)}
    memo_id = await sent_with_file(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent(), device=keys[a.user_id])
    await assign(hotel, b, memo_id, hotel.author)
    assert (await card(hotel, b, memo_id)).status is Status.REVISING
    assert memo_id in await waiting(hotel, hotel.author)
    assert memo_id not in await waiting(hotel, b)

    new_file = await stage_file(hotel, hotel.author, memo_id, NEW_PDF, "Счёт 2.pdf")
    saved = await revise(
        hotel,
        hotel.author,
        memo_id,
        edit(title="Закупка 42 полотенец", attachment_ids=[new_file]),
        device=hotel.author_device,
    )
    assert (saved.number, saved.handed_to_id, saved.submitted_to_id) == (2, None, b.user_id)
    assert saved.signed_before == {a.user_id: 1} and saved.approver_ids == []

    shown = await card(hotel, b, memo_id)
    assert (shown.status, shown.current_stage, shown.revision) == (Status.SIGNING, 2, 2)
    assert (shown.title, shown.body) == ("Закупка 42 полотенец", EDITED)
    assert [(f.position, f.name, f.sha256) for f in shown.attachments] == [
        (1, "Счёт 2.pdf", hashlib.sha256(NEW_PDF).hexdigest())
    ]
    first, second = shown.revisions
    assert (first.title, first.body, second.title) == (TITLE, BODY, "Закупка 42 полотенец")
    assert [(f.position, f.name, f.sha256) for f in first.attachments] == [
        (1, "Счёт.pdf", hashlib.sha256(PDF).hexdigest())
    ]
    assert (second.editor_id, second.assigned_by_id) == (hotel.author.user_id, b.user_id)
    assert second.proof_status is ProofStatus.VERIFIED

    with tenant_context(hotel.tenant_id):
        [task] = await memos_api.list_assignments(b)
    assert (task.title, task.revision) == ("Закупка 42 полотенец", 2)
    # Строка «Ждут меня» — уже с заголовком и вложениями последней редакции.
    row = (await waiting(hotel, b))[memo_id]
    assert (row.title, row.attachments_count) == ("Закупка 42 полотенец", 1)
    await sign(hotel, b, memo_id, 2, device=keys[b.user_id])
    assert await sign(hotel, boss, memo_id, 2, device=keys[boss.user_id]) is Status.APPROVED

    done = await card(hotel, hotel.author, memo_id)
    assert done.content_intact
    assert [(r.revision, r.proof_status) for r in done.signatures] == [
        (1, ProofStatus.VERIFIED),
        (1, ProofStatus.VERIFIED),
        (2, ProofStatus.VERIFIED),
        (2, ProofStatus.VERIFIED),
    ]
    # Согласованную не правят; прежний файл открывается и дальше — он в первой редакции.
    assert await refusal(hotel, memos_api.begin_revision(boss, memo_id, edit(2))) == (WRONG, None)
    with tenant_context(hotel.tenant_id):
        old = await memos_api.read_attachment(boss, memo_id, first.attachments[0].id)
        printed = await memos_api.read_attachment_to_print(boss, memo_id, first.attachments[0].id)
    assert (old.data, printed.position, printed.replaced_in) == (PDF, 1, 2)


async def test_answer_lands_on_the_shown_revision(hotel: Hotel) -> None:
    """Карточка с прежней редакцией — ERR-MEMO-002 и у «Подписать», и у отказа; без номера — тоже,
    раз редакции есть. До первой правки номер не обязателен: страница открыта до доработок."""
    await set_up(hotel)
    memo_id = await sent_memo(hotel)
    await act(hotel, hotel.signer_a, memo_id, memos_api.SignIntent())
    await revise(hotel, hotel.signer_b, memo_id)
    stale: tuple[memos_api.MemoIntent, ...] = (
        memos_api.SignIntent(revision=1),
        memos_api.SignIntent(),
        memos_api.RejectIntent(comment="Нет", revision=1),
        memos_api.ReturnIntent(comment="Заново", revision=3),
    )
    for intent in stale:
        call = memos_api.begin_action(hotel.signer_b, memo_id, intent)
        assert await refusal(hotel, call) == (WRONG, "outdated")
    await sign(hotel, hotel.signer_b, memo_id, 2)


async def test_who_may_change_and_when(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await sent_memo(hotel)
    begin = memos_api.begin_revision
    # Автор без поручения, следующий этап (записки ещё не видит) и посторонний.
    assert await refusal(hotel, begin(hotel.author, memo_id, edit())) == (NOT_FOUND, None)
    assert await refusal(hotel, begin(hotel.boss, memo_id, edit())) == (NOT_FOUND, None)
    assert await refusal(hotel, begin(hotel.outsider, memo_id, edit())) == (NOT_FOUND, None)
    assert await refusal(hotel, begin(hotel.signer_a, memo_id, edit(body=BODY))) == (
        INVALID,
        "unchanged",
    )
    fields = memos_api.DepositFields.model_validate(
        {"event_date": "2027-01-10", "cancel_date": "2027-01-01", "prepayment": "100"}
    )
    assert await refusal(hotel, begin(hotel.signer_a, memo_id, edit(deposit=fields))) == (
        INVALID,
        "not_deposit_template",
    )
    # Исполнитель цепочки правит только в свою очередь.
    await assign(hotel, hotel.signer_a, memo_id, hotel.author, hotel.senior)
    assert await refusal(hotel, begin(hotel.senior, memo_id, edit())) == (WRONG, None)
    assert await refusal(hotel, begin(hotel.signer_a, memo_id, edit())) == (WRONG, None)
    saved = await revise(hotel, hotel.author, memo_id)
    assert (saved.handed_to_id, saved.submitted_to_id) == (hotel.senior.user_id, None)
    # Начатая доработка заканчивается и при снятом флаге, новая — нет.
    await configure(hotel.tenant_id)
    saved = await revise(hotel, hotel.senior, memo_id, edit(2, body="Правка старшего"))
    assert saved.submitted_to_id == hotel.signer_a.user_id
    assert await refusal(hotel, begin(hotel.signer_a, memo_id, edit(3))) == (WRONG, None)
    with pytest.raises(ValidationError):
        edit(attachment_ids=[memo_id, memo_id])


async def test_title_and_numbers_of_ordered_memos_stay_with_their_rules(hotel: Hotel) -> None:
    """У выплаты заголовок — из порядка, номер карты в тексте маскируется; у записки банкета
    расчёт остаётся прежним и входит в новую редакцию."""
    await payout.set_up(hotel, memo_revisions_enabled=True)
    memo_id = await payout.sent(hotel)
    signer = payout.signers(hotel)[0]
    call = memos_api.begin_revision(signer, memo_id, edit(title="Премия"))
    assert await refusal(hotel, call) == (INVALID, "title_by_route")
    body = "Доплата на карту 4400 4301 2345 6789."
    await revise(hotel, signer, memo_id, edit(body=body))
    shown = await card(hotel, signer, memo_id)
    assert "4400" not in shown.body and shown.revision == 2 and shown.content_intact


async def test_earnings_go_to_rework_only_to_the_author(hotel: Hotel) -> None:
    """В записке о выплате и банкете — кому и сколько платят (spec 0117 §9): поручить её доработку
    можно только автору, другой сотрудник её не увидит; самому подписанту править можно."""
    await payout.set_up(hotel, memo_revisions_enabled=True)
    memo_id = await payout.sent(hotel)
    signer, stranger = payout.signers(hotel)[0], hotel.signer_b
    for people in ((stranger,), (hotel.author, stranger)):
        call = assign(hotel, signer, memo_id, *people)
        assert await refusal(hotel, call) == (INVALID, "author_revises")
    assert await refusal(hotel, memos_api.get_memo(stranger, memo_id)) == (NOT_FOUND, None)
    await assign(hotel, signer, memo_id, hotel.author)
    assert (await card(hotel, hotel.author, memo_id)).status is Status.REVISING


async def test_banquet_memo_keeps_its_calculation(hotel: Hotel) -> None:
    await banquet.set_up(hotel, memo_revisions_enabled=True)
    kind = banquet.SERVICE
    memos = await banquet.sent(hotel)
    signer = banquet.first_signer(hotel, kind)
    before = await card(hotel, signer, memos[kind])
    await revise(hotel, signer, memos[kind])
    shown = await card(hotel, signer, memos[kind])
    assert shown.body == EDITED and shown.title == before.title
    assert shown.banquet == before.banquet and shown.content_intact
    # Мероприятие отменили, пока записка на доработке: она закрывается вместе с ним.
    other = next(other for other in memos if other is not kind)
    call = assign(hotel, banquet.first_signer(hotel, other), memos[other], hotel.outsider)
    assert await refusal(hotel, call) == (INVALID, "author_revises")
    await assign(hotel, banquet.first_signer(hotel, other), memos[other], hotel.author)
    await banquet.close(hotel, memos[kind], banquet.CANCEL)
    closed = await card(hotel, hotel.author, memos[other])
    assert (closed.status, closed.revision_task) == (Status.WITHDRAWN, None)
    assert MemoRouteKind(kind) is kind


async def test_banquet_taken_off_execution_confirms_the_last_revision(hotel: Hotel) -> None:
    """Согласованная с правкой записка банкета снята вместе с мероприятием: отметка подтверждает
    последнюю редакцию и сходится."""
    await banquet.set_up(hotel, memo_revisions_enabled=True)
    kind = banquet.SERVICE
    memos = await banquet.sent(hotel)
    await revise(hotel, banquet.first_signer(hotel, kind), memos[kind])
    for signer in banquet.signers(hotel, kind):
        await sign(hotel, signer, memos[kind], 2)
    await banquet.close(hotel, memos[kind], banquet.CANCEL)
    shown = await card(hotel, hotel.author, memos[kind])
    assert shown.execution is not None
    assert [mark.proof_status for mark in shown.execution.history] == [ProofStatus.PASSWORD_ONLY]
    assert shown.execution.state is memos_api.ExecutionState.CANCELLED


async def test_money_memo_goes_to_execution_with_the_new_file(hotel: Hotel) -> None:
    """Денежная записка: последний счёт не убрать, замена счёта подписей заново не собирает, и на
    исполнение она приходит с новой редакцией."""
    await payment.set_up(hotel, memo_revisions_enabled=True)
    memo_id = await payment.sent(hotel)
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.current_stage is not None
    signer = next(
        person
        for person in (hotel.signer_a, hotel.signer_b, hotel.boss, hotel.senior)
        if person.user_id == next(r.user_id for r in shown.signatures if r.stage)
    )
    call = memos_api.begin_revision(signer, memo_id, edit(attachment_ids=[]))
    assert await refusal(hotel, call) == (INVALID, "basis_required")
    new_file = await stage_file(hotel, signer, memo_id)
    await revise(hotel, signer, memo_id, edit(body=shown.body, attachment_ids=[new_file]))
    changed = await card(hotel, signer, memo_id)
    assert [f.name for f in changed.attachments] == ["2.pdf"]
    assert changed.payment_method == shown.payment_method and changed.content_intact


async def test_text_of_a_foreign_form_is_refused_files_are_not(hotel: Hotel) -> None:
    """Текст закупки ведёт её форма (spec 0093 §4): функция кабинета отказывает правке текста на
    обоих шагах, а счёт заменить можно."""
    await set_up(hotel)
    memo_id = await sent_with_file(hotel)
    asked: list[uuid.UUID] = []

    async def by_form(session: AsyncSession, found: uuid.UUID) -> None:
        asked.append(found)
        raise AppError(code=INVALID, message="form", status_code=422, details=[])

    signer = hotel.signer_a
    call = memos_api.begin_revision(signer, memo_id, edit(), on_text=by_form)
    assert (await refusal(hotel, call))[0] == INVALID and asked == [memo_id]
    new_file = await stage_file(hotel, signer, memo_id)
    only_files = edit(body=BODY, attachment_ids=[new_file])
    with tenant_context(hotel.tenant_id):
        await memos_api.begin_revision(signer, memo_id, only_files, on_text=by_form)
    assert asked == [memo_id]


async def test_new_draft_based_on_the_last_revision(hotel: Hotel) -> None:
    """«Вернуть автору» после доработки: новая записка несёт заголовок, текст и файлы последней
    редакции."""
    await set_up(hotel)
    memo_id = await sent_with_file(hotel)
    new_file = await stage_file(hotel, hotel.signer_a, memo_id)
    await revise(hotel, hotel.signer_a, memo_id, edit(title="Новый", attachment_ids=[new_file]))
    returned = memos_api.ReturnIntent(comment="Заново", revision=2)
    await act(hotel, hotel.signer_a, memo_id, returned)
    with tenant_context(hotel.tenant_id):
        copy = await memos_api.create_based_on(hotel.author, memo_id)
    fresh = await card(hotel, hotel.author, copy.id)
    assert (fresh.title, fresh.body, fresh.revision) == ("Новый", EDITED, 1)
    assert [(f.position, f.name) for f in fresh.attachments] == [(1, "2.pdf")]
