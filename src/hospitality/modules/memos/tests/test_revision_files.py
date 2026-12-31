"""Файлы новой редакции (spec 0095 §5.2, #1957): до сдачи их видит только приложивший, пределы и
право, подмена файла прежней редакции, уборка несданного и хранение."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.models import MemoAttachment
from hospitality.modules.memos.tests.conftest import Hotel, act, sent_memo
from hospitality.modules.memos.tests.revisions import (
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
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.modules.memos.tests.test_archive import _shift
from hospitality.modules.memos.tests.test_attachments import (
    FakeFileStorageAdapter,
    _age,
    _attachment_rows,
    _expire,
    _replace_stored_bytes,
)
from hospitality.modules.memos.tests.test_deposit_refund import _sent, _setup
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context

WRONG = memos_api.ERR_MEMO_WRONG_STATE
NOT_FOUND = memos_api.ERR_MEMO_NOT_FOUND
INVALID = "ERR-PLATFORM-002"


async def test_staged_file_is_seen_only_by_its_owner(hotel: Hotel) -> None:
    """Приложенный файл — не часть записки: другим его нет ни на карточке, ни по ссылке, ни в
    печати, подпись он не меняет; убрать его может только приложивший."""
    await set_up(hotel)
    memo_id = await sent_with_file(hotel)
    editor = hotel.signer_a
    file_id = await stage_file(hotel, editor, memo_id)
    mine, others = await card(hotel, editor, memo_id), await card(hotel, hotel.author, memo_id)
    assert [(f.id, f.name) for f in mine.staged_files] == [(file_id, "2.pdf")]
    assert others.staged_files == [] and mine.attachments == others.attachments
    assert mine.content_intact and len(mine.attachments) == 1
    for staff in (hotel.author, hotel.outsider):
        call = memos_api.read_attachment(staff, memo_id, file_id)
        assert await refusal(hotel, call) == (NOT_FOUND, None)
        remove = memos_api.remove_revision_file(staff, memo_id, file_id)
        assert await refusal(hotel, remove) == (NOT_FOUND, None)
    printed = memos_api.read_attachment_to_print(editor, memo_id, file_id)
    assert await refusal(hotel, printed) == (NOT_FOUND, None)
    # Чужой приложенный файл в свою редакцию не взять — как и файл другой записки.
    with tenant_context(hotel.tenant_id):
        assert (await memos_api.read_attachment(editor, memo_id, file_id)).data
    other = await sent_with_file(hotel)
    foreign = (await card(hotel, editor, other)).attachments[0].id
    for unknown in (foreign, uuid.uuid4()):
        begin = memos_api.begin_revision(editor, memo_id, edit(attachment_ids=[unknown]))
        assert await refusal(hotel, begin) == (INVALID, "unknown_attachment")
    with tenant_context(hotel.tenant_id):
        await memos_api.remove_revision_file(editor, memo_id, file_id)
    assert (await card(hotel, editor, memo_id)).staged_files == []


async def test_who_may_attach_and_how_much(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await sent_memo(hotel)
    check = memos_api.check_revision_file
    assert await refusal(hotel, check(hotel.author, memo_id)) == (NOT_FOUND, None)
    assert await refusal(hotel, check(hotel.outsider, memo_id)) == (NOT_FOUND, None)
    for _ in range(memos_api.MAX_ATTACHMENTS):
        await stage_file(hotel, hotel.signer_a, memo_id)
    assert (await refusal(hotel, check(hotel.signer_a, memo_id)))[1] == "too_many_attachments"
    await act(hotel, hotel.signer_a, memo_id, memos_api.SignIntent())
    assert await refusal(hotel, check(hotel.signer_a, memo_id)) == (WRONG, None)  # уже подписал
    await assign(hotel, hotel.signer_b, memo_id, hotel.author)
    assert await refusal(hotel, check(hotel.signer_b, memo_id)) == (WRONG, None)  # очередь автора
    await stage_file(hotel, hotel.author, memo_id)
    # Приём вложений выключен — доработка текста остаётся, прикладывать нечем.
    await set_up(hotel, memo_attachments_enabled=False)
    assert await refusal(hotel, check(hotel.author, memo_id)) == (NOT_FOUND, None)
    assert (await revise(hotel, hotel.author, memo_id)).number == 2


async def test_files_of_all_revisions_are_limited(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Предел новых файлов на записку: карточка читает каждый, чтобы сверить сумму."""
    for module in ("revision_files", "revising"):
        monkeypatch.setattr(f"hospitality.modules.memos.{module}.MAX_REVISION_FILES", 1)
    await set_up(hotel)
    memo_id = await sent_with_file(hotel)
    first = await stage_file(hotel, hotel.signer_a, memo_id)
    await revise(hotel, hotel.signer_a, memo_id, edit(attachment_ids=[first]))
    call = memos_api.check_revision_file(hotel.signer_a, memo_id)
    assert await refusal(hotel, call) == (INVALID, "too_many_revision_files")
    # Вернуть файл прежней редакции можно: нового он не добавляет.
    old = (await card(hotel, hotel.signer_a, memo_id)).revisions[0].attachments[0].id
    await revise(hotel, hotel.signer_a, memo_id, edit(2, attachment_ids=[first, old]))
    shown = await card(hotel, hotel.signer_a, memo_id)
    assert [(f.position, f.name) for f in shown.attachments] == [(1, "2.pdf"), (2, "Счёт.pdf")]
    assert shown.content_intact


async def test_swapped_file_of_an_old_revision_breaks_the_proofs(hotel: Hotel) -> None:
    """Файл, убранный доработкой, остаётся подписанным: подмена его байтов ломает и подпись под
    первой редакцией, и — цепочкой — подписи последующих."""
    await set_up(hotel)
    a, b = hotel.signer_a, hotel.signer_b
    keys = {staff.user_id: await _device(staff) for staff in (a, b)}
    memo_id = await sent_with_file(hotel)
    await act(hotel, a, memo_id, memos_api.SignIntent(), device=keys[a.user_id])
    await revise(hotel, b, memo_id, edit(attachment_ids=[]), device=keys[b.user_id])
    await sign(hotel, b, memo_id, 2, device=keys[b.user_id])
    before = await card(hotel, hotel.author, memo_id)
    assert before.content_intact and before.attachments == []
    [row] = await _attachment_rows(hotel)
    with tenant_context(hotel.tenant_id):
        await _replace_stored_bytes(row.file_id, PDF + b"forged")
    after = await card(hotel, hotel.author, memo_id)
    assert not after.content_intact
    assert [r.proof_status for r in after.signatures if r.signed_at is not None] == [
        ProofStatus.MISMATCH
    ] * 3
    assert after.revisions[1].proof_status is ProofStatus.MISMATCH


async def test_file_swapped_between_the_steps_stops_the_revision(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await sent_with_file(hotel)
    file_id = await stage_file(hotel, hotel.signer_a, memo_id)
    draft = edit(attachment_ids=[file_id])
    row = next(r for r in await _attachment_rows(hotel) if r.id == file_id)
    device = await _device(hotel.signer_a)
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_revision(hotel.signer_a, memo_id, draft)
        await _replace_stored_bytes(row.file_id, PDF + b"other")
        answer = memos_api.PasskeyAnswer(
            challenge_id=request.challenge_id, credential_json=device.sign(request.options_json)
        )
    call = memos_api.complete_revision(hotel.signer_a, memo_id, draft, answer)
    assert (await refusal(hotel, call))[0] == "ERR-AUTH-017"  # ключ подписал не те байты
    assert (await card(hotel, hotel.signer_a, memo_id)).revision == 1


async def test_retention_takes_abandoned_and_every_revision_file(
    hotel: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Несданный файл уходит, когда записка закрыта или вышел срок черновиков; файлы всех редакций
    живут до срока записки и удаляются с ней."""
    await set_up(hotel)
    memo_id = await sent_with_file(hotel)
    used = await stage_file(hotel, hotel.signer_a, memo_id)
    await revise(hotel, hotel.signer_a, memo_id, edit(attachment_ids=[used]))
    abandoned = await stage_file(hotel, hotel.signer_a, memo_id)
    assert await _expire(hotel) == 0
    assert len(fake_file_storage.keys()) == 3  # записка на подписи — правка ещё идёт
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(MemoAttachment)
                .where(MemoAttachment.id == abandoned)
                .values(created_at=utc_now() - timedelta(days=91))
            )
    await _expire(hotel)
    assert {row.id for row in await _attachment_rows(hotel)} >= {used}
    assert len(fake_file_storage.keys()) == 2
    await stage_file(hotel, hotel.signer_a, memo_id)
    with tenant_context(hotel.tenant_id):
        await memos_api.withdraw(hotel.author, memo_id)
    await _expire(hotel)
    assert len(fake_file_storage.keys()) == 2  # закрыта — несданный больше не нужен
    await _shift(hotel, memo_id, sent_at=utc_now() - timedelta(days=5000))
    await _age(hotel, memo_id, 1)
    assert await _expire(hotel) == 1
    assert fake_file_storage.keys() == []


async def test_deposit_refund_without_the_flag_keeps_title_and_files(hotel: Hotel) -> None:
    """Флаг доработки выключен — у «Возврата депозита» правятся текст и поля, как раньше."""
    await _setup(hotel, check=(hotel.signer_a, hotel.signer_b))
    memo_id = await _sent(hotel)
    call = memos_api.begin_revision(hotel.signer_a, memo_id, edit(title="Другой"))
    assert await refusal(hotel, call) == (INVALID, "revisions_disabled")
    check = memos_api.check_revision_file(hotel.signer_a, memo_id)
    assert await refusal(hotel, check) == (NOT_FOUND, None)
