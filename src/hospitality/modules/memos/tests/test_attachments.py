"""Вложения записки (spec 0077 §5.2, §12, #1369): приём только автором черновика и при
флаге отеля, место в «Приложениях», чтение участником, подпись покрывает байты файла и
имя, «на основе» копирует, ретеншн удаляет файл раньше строки."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable
from datetime import timedelta
from typing import Protocol

import pytest
from sqlalchemy import select, text, update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.codec import seal_attachment_name
from hospitality.modules.memos.models import Memo, MemoAttachment
from hospitality.modules.memos.tests.conftest import (
    IP,
    Hotel,
    act,
    configure,
    draft,
    sent_memo,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device, _mark
from hospitality.modules.memos.tests.test_archive import (
    MARCH_START,
    _Builder,
    _download,
    _make_keeper,
    _shift,
)
from hospitality.platform.file_content import encrypt_object
from hospitality.platform.files import UploadedFile, file_response
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.config import file_encryption_key_bytes, get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.file_storage import get_file_storage
from hospitality.shared.tenancy import tenant_context
from tests.test_file_content import make_png, make_xlsx
from tests.test_staff_auth import PASSWORD

PDF = b"%PDF-1.4\n% commercial offer: 40 towels\n"


class FakeFileStorageAdapter(Protocol):
    """Fake-адаптер хранилища из фикстуры `fake_file_storage` — модуль не импортирует
    `integrations` и в тестах (контракт import-linter)."""

    def keys(self) -> list[str]: ...

    async def delete(self, key: str) -> None: ...


SIGN = memos_api.SignIntent()


@pytest.fixture
async def accepting(hotel: Hotel) -> Hotel:
    await configure(hotel.tenant_id, memo_attachments_enabled=True)
    return hotel


async def _code(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return error.value.code


async def _attach(hotel: Hotel, memo_id: uuid.UUID, data: bytes, name: str) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        return (await memos_api.attach_file(hotel.author, memo_id, data, name)).id


async def _card(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(staff, memo_id)


async def _draft_with_offer(hotel: Hotel) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel))
    await _attach(hotel, memo_id, PDF, "КП_мебель.pdf")
    return memo_id


async def _sent_with_offer(hotel: Hotel) -> uuid.UUID:
    memo_id = await _draft_with_offer(hotel)
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    return memo_id


async def _replace_stored_bytes(file_id: uuid.UUID, data: bytes) -> None:
    """Подмена файла на томе тем, у кого есть ключ шифрования (§5.2, «Отвергнуто»)."""
    async with session_scope() as session:
        row = await session.get(UploadedFile, file_id)
        assert row is not None
        key = file_encryption_key_bytes(get_settings())
        assert key is not None
        blob = encrypt_object(data, key, row.storage_key)
        await get_file_storage().put(row.storage_key, blob, row.content_type)


async def _attachment_rows(hotel: Hotel) -> list[MemoAttachment]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(MemoAttachment)))


async def test_author_attaches_in_order_and_participants_open_files(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Порядок прикрепления — место в «Приложениях»; имя — шифртекстом, в `uploaded_files`
    нейтральное; файл открывает участник, дошедший до своего этапа, остальным — 001."""
    hotel = accepting
    memo_id = await _draft_with_offer(hotel)
    await _attach(hotel, memo_id, make_png((900, 600)), "C:\\фото\\поломка.jpg")
    await _attach(hotel, memo_id, make_xlsx(), "Смета.xlsx")

    card = await _card(hotel, hotel.author, memo_id)
    assert [(a.position, a.name) for a in card.attachments] == [
        (1, "КП_мебель.pdf"),
        (2, "поломка.webp"),
        (3, "Смета.xlsx"),
    ]
    assert card.attachments[0].sha256 == hashlib.sha256(PDF).hexdigest()
    assert card.attachments[0].size_bytes == len(PDF)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            names = set(await session.scalars(select(UploadedFile.original_name)))
            blobs = b"".join(
                await session.scalars(text("SELECT name_ciphertext FROM memo_attachments"))
            )
    assert names == {"вложение.pdf", "вложение.webp", "вложение.xlsx"}
    assert "КП_мебель".encode() not in blobs

    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    offer_id = card.attachments[0].id
    with tenant_context(hotel.tenant_id):
        stored = await memos_api.read_attachment(hotel.signer_a, memo_id, offer_id)
        assert stored.data == PDF
        response = file_response(stored)
        for stranger in (hotel.outsider, hotel.other_manager, hotel.boss):
            code = await _code(memos_api.read_attachment(stranger, memo_id, offer_id))
            assert code == memos_api.ERR_MEMO_NOT_FOUND
        foreign = await memos_api.create_draft(hotel.author, draft(hotel))
        code = await _code(memos_api.read_attachment(hotel.author, foreign, offer_id))
        assert code == memos_api.ERR_MEMO_NOT_FOUND
    assert "%D0%9A%D0%9F_" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    assert len(fake_file_storage.keys()) == 3


async def test_printed_attachment_names_its_memo_and_registry_counts_files(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Печать (#1879): номер записки и место файла — тому же, кто его читает; у черновика номера
    нет. Реестр считает вложения одним запросом и файлов не читает."""
    hotel = accepting
    memo_id = await _draft_with_offer(hotel)
    photo = await _attach(hotel, memo_id, make_png(), "поломка.jpg")
    with tenant_context(hotel.tenant_id):
        read = memos_api.read_attachment_to_print
        assert await _code(read(hotel.author, memo_id, photo)) == "ERR-MEMO-001"
        await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
        printed = await read(hotel.signer_a, memo_id, photo)
        card = await memos_api.get_memo(hotel.author, memo_id)
        assert (printed.memo_number, printed.position) == (card.number, 2)
        assert printed.file == await memos_api.read_attachment(hotel.signer_a, memo_id, photo)
        assert await _code(read(hotel.outsider, memo_id, photo)) == "ERR-MEMO-001"
        assert await _code(read(hotel.author, uuid.uuid4(), photo)) == "ERR-MEMO-001"

        plain = await memos_api.create_draft(hotel.author, draft(hotel))
        stored = fake_file_storage.keys()
        for key in stored:
            await fake_file_storage.delete(key)  # список файлов не читает
        mine = await memos_api.list_memos(hotel.author, memos_api.MemoBox.MINE)
        assert {memo.id: memo.attachments_count for memo in mine} == {memo_id: 2, plain: 0}
        assert card.attachments_count == 2


async def test_only_the_author_attaches_to_a_draft_while_the_hotel_accepts(
    hotel: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Флаг выключен — как выключенный раздел; не автор, объяснительная — 001; после
    отправки — 002; шестой — `too_many_attachments`. Отказ не оставляет файла."""
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel))
    assert await _code(_attach(hotel, memo_id, PDF, "a.pdf")) == memos_api.ERR_MEMO_NOT_FOUND
    await configure(hotel.tenant_id, memo_attachments_enabled=True)
    with tenant_context(hotel.tenant_id):
        code = await _code(memos_api.attach_file(hotel.signer_a, memo_id, PDF, "a.pdf"))
        assert code == memos_api.ERR_MEMO_NOT_FOUND
        explanation = await memos_api.create_explanation(
            hotel.author,
            memos_api.ExplanationDraftInput(
                title="Опоздание", body="Опоздал из-за автобуса.", addressee_id=hotel.boss.user_id
            ),
        )
    assert await _code(_attach(hotel, explanation, PDF, "a.pdf")) == memos_api.ERR_MEMO_NOT_FOUND
    for number in range(memos_api.MAX_ATTACHMENTS):
        await _attach(hotel, memo_id, PDF + str(number).encode(), f"{number}.pdf")
    with pytest.raises(AppError) as error:
        await _attach(hotel, memo_id, PDF, "6.pdf")
    assert error.value.details == [{"field": "file", "reason": "too_many_attachments"}]
    assert error.value.message == "К записке можно прикрепить не больше 5 файлов."
    assert len(fake_file_storage.keys()) == memos_api.MAX_ATTACHMENTS

    sent = await sent_memo(hotel)
    assert await _code(_attach(hotel, sent, PDF, "a.pdf")) == memos_api.ERR_MEMO_WRONG_STATE
    assert len(fake_file_storage.keys()) == memos_api.MAX_ATTACHMENTS


async def test_removing_deletes_the_file_and_closes_the_gap(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    hotel = accepting
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel))
    ids = [await _attach(hotel, memo_id, PDF + bytes([n]), f"{n}.pdf") for n in range(3)]
    with tenant_context(hotel.tenant_id):
        code = await _code(memos_api.remove_attachment(hotel.signer_a, memo_id, ids[1]))
        assert code == memos_api.ERR_MEMO_NOT_FOUND
        await memos_api.remove_attachment(hotel.author, memo_id, ids[1])
    card = await _card(hotel, hotel.author, memo_id)
    assert [(a.position, a.name) for a in card.attachments] == [(1, "0.pdf"), (2, "2.pdf")]
    assert len(fake_file_storage.keys()) == 2
    await _attach(hotel, memo_id, PDF, "3.pdf")
    card = await _card(hotel, hotel.author, memo_id)
    assert [a.position for a in card.attachments] == [1, 2, 3]


async def test_signature_covers_every_byte_and_the_name_of_each_file(accepting: Hotel) -> None:
    """Подменённый на томе файл и правленое в базе имя — `content_intact = false` и
    несходящаяся подпись ключом, как правка текста (§5.2)."""
    hotel = accepting
    memo_id = await _sent_with_offer(hotel)
    await act(hotel, hotel.signer_a, memo_id, SIGN)
    card = await _card(hotel, hotel.author, memo_id)
    assert card.content_intact is True
    statuses = {row.user_id: row.proof_status for row in card.signatures}
    assert statuses[hotel.author.user_id] is ProofStatus.VERIFIED

    [row] = await _attachment_rows(hotel)
    with tenant_context(hotel.tenant_id):
        await _replace_stored_bytes(row.file_id, PDF[:-1] + b"1")
    card = await _card(hotel, hotel.author, memo_id)
    statuses = {row.user_id: row.proof_status for row in card.signatures}
    assert card.content_intact is False
    assert statuses[hotel.author.user_id] is ProofStatus.MISMATCH

    with tenant_context(hotel.tenant_id):
        await _replace_stored_bytes(row.file_id, PDF)
        assert (await _card(hotel, hotel.author, memo_id)).content_intact is True
        async with session_scope() as session:
            await session.execute(
                update(MemoAttachment)
                .where(MemoAttachment.id == row.id)
                .values(name_ciphertext=seal_attachment_name(row, "КП_другой.pdf"))
            )
    assert (await _card(hotel, hotel.author, memo_id)).content_intact is False


async def test_file_swapped_between_the_two_steps_stops_the_signature(accepting: Hotel) -> None:
    """Подтверждение относится к прочитанным байтам: файл сменился между открытием окна
    и ответом — предмет подтверждения другой, подпись не ставится (вызов окна привязан
    к прежней сумме — ERR-AUTH-017; сменился позже, под блокировкой, — ERR-MEMO-002)."""
    hotel = accepting
    memo_id = await _sent_with_offer(hotel)
    [row] = await _attachment_rows(hotel)
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_action(hotel.signer_a, memo_id, SIGN)
        await _replace_stored_bytes(row.file_id, PDF + b"%changed")
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        code = await _code(memos_api.complete_action(hotel.signer_a, memo_id, SIGN, answer))
    assert code in {"ERR-MEMO-002", "ERR-AUTH-017"}
    card = await _card(hotel, hotel.author, memo_id)
    assert {r.user_id: r.response for r in card.signatures}[hotel.signer_a.user_id] is None


async def test_card_refuses_when_storage_does_not_give_the_file(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    hotel = accepting
    memo_id = await _sent_with_offer(hotel)
    stored_keys = list(fake_file_storage.keys())  # адаптер, а не словарь
    for key in stored_keys:
        await fake_file_storage.delete(key)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.get_memo(hotel.author, memo_id)) == "ERR-FILES-006"
        assert await _code(memos_api.begin_action(hotel.signer_a, memo_id, SIGN)) == (
            "ERR-FILES-006"
        )


async def test_based_on_copies_files_byte_for_byte(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """«На основе» (§3.6): та же сумма и имя, свой файл — удаление возвращённой по сроку
    не отнимет его у новой."""
    hotel = accepting
    memo_id = await _sent_with_offer(hotel)
    await act(hotel, hotel.signer_a, memo_id, memos_api.ReturnIntent(comment="Добавьте счёт"))
    with tenant_context(hotel.tenant_id):
        new_id = (await memos_api.create_based_on(hotel.author, memo_id)).id
    source = (await _card(hotel, hotel.author, memo_id)).attachments
    copy = (await _card(hotel, hotel.author, new_id)).attachments
    assert [(a.name, a.sha256) for a in copy] == [(a.name, a.sha256) for a in source]
    rows = {row.memo_id: row.file_id for row in await _attachment_rows(hotel)}
    assert rows[memo_id] != rows[new_id]
    assert len(fake_file_storage.keys()) == 2


async def _age(hotel: Hotel, memo_id: uuid.UUID, days: int) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(Memo)
                .where(Memo.id == memo_id)
                .values(updated_at=utc_now() - timedelta(days=days))
            )


async def _expire(hotel: Hotel) -> int:
    with tenant_context(hotel.tenant_id):
        return await memos_api.delete_expired_memos(drafts_before=utc_now() - timedelta(days=90))


async def test_retention_deletes_files_before_the_memo(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Файл удаляется раньше строки записи; не удалился — запись ждёт следующего прохода
    целиком, файл без строки не остаётся."""
    hotel = accepting
    old = await _draft_with_offer(hotel)
    fresh = await _draft_with_offer(hotel)
    await _age(hotel, old, 91)
    real_delete = fake_file_storage.delete

    async def broken(key: str) -> None:
        raise OSError("disk")

    monkeypatch.setattr(fake_file_storage, "delete", broken)
    assert await _expire(hotel) == 0
    assert len(await _attachment_rows(hotel)) == 2
    monkeypatch.setattr(fake_file_storage, "delete", real_delete)
    assert await _expire(hotel) == 1
    assert [row.memo_id for row in await _attachment_rows(hotel)] == [fresh]
    assert len(fake_file_storage.keys()) == 1
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            assert len(list(await session.scalars(select(UploadedFile.id)))) == 1


async def test_month_archive_carries_attachments_and_their_signed_parts(accepting: Hotel) -> None:
    """Архив месяца (spec 0088 §4.1): вложения записки в данных и `attachment:<сумма>:<имя>`
    последней частью подписанного содержимого в доказательствах."""
    hotel = accepting
    await _make_keeper(hotel, hotel.outsider)
    memo_id = await _sent_with_offer(hotel)
    for staff in (hotel.signer_a, hotel.signer_b, hotel.boss):
        await act(hotel, staff, memo_id, SIGN)
    await _shift(hotel, memo_id, sent_at=MARCH_START, decided_at=MARCH_START + timedelta(hours=1))

    builder = _Builder()
    [archived] = (await _download(hotel, hotel.outsider, builder=builder)).memos

    [offer] = archived.attachments
    assert (offer.position, offer.name, offer.size_bytes) == (1, "КП_мебель.pdf", len(PDF))
    assert archived.evidence.content[-1] == f"attachment:{offer.sha256}:КП_мебель.pdf"
    assert archived.content_intact is True
    # Сборщик читает файлы вложений месяца читателем модуля (spec 0088 §4) — и только их.
    assert builder.files == {offer.id: PDF}
    assert builder.read is not None
    with tenant_context(hotel.tenant_id):
        assert await _code(builder.read(uuid.uuid4())) == "ERR-MEMO-001"


async def test_acknowledgement_covers_the_attachments_too(accepting: Hotel) -> None:
    """Записка без подписантов — только «На ознакомление» (§13.3) — с вложением: части
    `ack:` и затем `attachment:`; ознакомляемый открывает файл и отмечается ключом —
    подпись ключа сходится с тем же хэшем, что у листа и архива (§5.2 × §13.5)."""
    hotel = accepting
    await configure(
        hotel.tenant_id, memo_attachments_enabled=True, memo_acknowledgements_enabled=True
    )
    reader = hotel.senior
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(
            hotel.author,
            draft(hotel, signers=()).model_copy(update={"ack_user_ids": (reader.user_id,)}),
        )
    await _attach(hotel, memo_id, PDF, "КП_мебель.pdf")
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)

    [offer] = (await _card(hotel, reader, memo_id)).attachments
    with tenant_context(hotel.tenant_id):
        assert (await memos_api.read_attachment(reader, memo_id, offer.id)).data == PDF
    await _mark(hotel, reader, memo_id, device=await _device(reader))
    card = await _card(hotel, hotel.author, memo_id)
    assert card.content_intact is True
    assert [row.proof_status for row in card.acknowledgements] == [ProofStatus.VERIFIED]

    await _shift(hotel, memo_id, sent_at=MARCH_START + timedelta(days=3))
    await _make_keeper(hotel, hotel.outsider)
    [archived] = (await _download(hotel, hotel.outsider)).memos
    assert list(archived.evidence.content[6:]) == [
        f"ack:{reader.user_id}",
        f"attachment:{offer.sha256}:КП_мебель.pdf",
    ]
    assert archived.content_intact is True
    assert [row.proof_status for row in archived.acknowledgements] == [ProofStatus.VERIFIED]
