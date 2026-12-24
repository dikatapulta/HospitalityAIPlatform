"""Потолки вложений записки (spec 0077 §5.2, sec#62, sec#63): объём неотправленных записей
автора — и копиями «на основе», проверка до чтения тела и одна «на основе» у возвращённой
записки с вложениями."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable

import pytest
from sqlalchemy import func, select

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos import attachments, service
from hospitality.modules.memos.attachments import CopiedAttachment
from hospitality.modules.memos.models import Memo, MemoAttachment
from hospitality.modules.memos.tests.conftest import Hotel, act, draft
from hospitality.modules.memos.tests.test_attachments import (
    PDF,
    FakeFileStorageAdapter,
    _attach,
    _code,
    _draft_with_offer,
    _sent_with_offer,
    accepting,  # noqa: F401  (фикстура для pytest)
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

_FULL = [{"field": "file", "reason": "unsent_attachments_full"}]


async def _new_draft(hotel: Hotel) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        return await memos_api.create_draft(hotel.author, draft(hotel))


async def test_unsent_attachments_have_a_ceiling_per_author(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Считаются черновики и отозванные черновики автора, отправленные — нет; сверх потолка
    файл не остаётся в хранилище; заполненный потолок отказывает до файла."""
    hotel = accepting
    assert memos_api.UNSENT_MAX_BYTES == 100 * 1024 * 1024
    monkeypatch.setattr(attachments, "UNSENT_MAX_BYTES", 2 * len(PDF))
    await _sent_with_offer(hotel)  # отправленная — вне потолка
    first = await _draft_with_offer(hotel)
    second = await _new_draft(hotel)

    with pytest.raises(AppError) as over:
        await _attach(hotel, second, PDF + b"x", "больше.pdf")
    assert over.value.details == _FULL
    assert over.value.message.startswith("В неотправленных записках уже")
    assert len(fake_file_storage.keys()) == 2

    await _attach(hotel, second, PDF, "ровно.pdf")  # ровно потолок — можно
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as full:
            await memos_api.check_attach(hotel.author, second)
        assert full.value.details == _FULL
        await memos_api.withdraw(hotel.author, first)
        with pytest.raises(AppError) as still:
            await memos_api.check_attach(hotel.author, second)
        assert still.value.details == _FULL
        # Потолок — у автора: соседу по отелю его черновики не мешают.
        neighbour = await memos_api.create_draft(
            hotel.signer_a, draft(hotel, signers=(hotel.signer_b, hotel.boss))
        )
        await memos_api.check_attach(hotel.signer_a, neighbour)
    assert len(fake_file_storage.keys()) == 3


async def test_check_before_the_body_refuses_like_attach(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    hotel = accepting
    memo_id = await _new_draft(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.check_attach(hotel.author, memo_id)
        stranger = await _code(memos_api.check_attach(hotel.signer_a, memo_id))
        assert stranger == memos_api.ERR_MEMO_NOT_FOUND
    sent = await _sent_with_offer(hotel)
    with tenant_context(hotel.tenant_id):
        assert await _code(memos_api.check_attach(hotel.author, sent)) == (
            memos_api.ERR_MEMO_WRONG_STATE
        )


async def _returned_with_offer(hotel: Hotel) -> uuid.UUID:
    memo_id = await _sent_with_offer(hotel)
    await act(hotel, hotel.signer_a, memo_id, memos_api.ReturnIntent(comment="Добавьте счёт"))
    return memo_id


async def _based_on_count(hotel: Hotel, source: uuid.UUID) -> int:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            count = await session.scalar(
                select(func.count()).select_from(Memo).where(Memo.based_on_id == source)
            )
    return int(count or 0)


async def test_returned_memo_with_files_gets_one_based_on(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter
) -> None:
    """Повтор — и два нажатия разом — открывает уже созданный черновик, файлы не копируются
    ещё раз; отправленный — открывается карточкой (`draft` — нет)."""
    hotel = accepting
    source = await _returned_with_offer(hotel)
    with tenant_context(hotel.tenant_id):
        first, second = await asyncio.gather(
            memos_api.create_based_on(hotel.author, source),
            memos_api.create_based_on(hotel.author, source),
        )
        again = await memos_api.create_based_on(hotel.author, source)
    assert first == second == again == memos_api.BasedOn(first.id, draft=True)
    assert await _based_on_count(hotel, source) == 1
    assert len(fake_file_storage.keys()) == 2

    await act(hotel, hotel.author, first.id, memos_api.SendIntent(), device=hotel.author_device)
    with tenant_context(hotel.tenant_id):
        after_send = await memos_api.create_based_on(hotel.author, source)
    assert after_send == memos_api.BasedOn(first.id, draft=False)
    assert len(fake_file_storage.keys()) == 2


async def test_returned_memo_without_files_keeps_new_drafts(accepting: Hotel) -> None:
    """Без вложений копировать нечего — «на основе» по-прежнему даёт новый черновик."""
    hotel = accepting
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(hotel.author, draft(hotel))
    await act(hotel, hotel.author, memo_id, memos_api.SendIntent(), device=hotel.author_device)
    await act(hotel, hotel.signer_a, memo_id, memos_api.ReturnIntent(comment="Уточните"))
    with tenant_context(hotel.tenant_id):
        one = await memos_api.create_based_on(hotel.author, memo_id)
        two = await memos_api.create_based_on(hotel.author, memo_id)
    assert one.id != two.id and one.draft and two.draft


async def test_based_on_copies_fit_the_unsent_ceiling(
    accepting: Hotel, fake_file_storage: FakeFileStorageAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Копии «на основе» входят в потолок неотправленных (sec#63): нет места — отказ до
    копирования; место заняли, пока шло копирование, — копии удаляются, черновика нет."""
    hotel = accepting
    source = await _returned_with_offer(hotel)
    monkeypatch.setattr(attachments, "UNSENT_MAX_BYTES", len(PDF))
    blocker = await _new_draft(hotel)
    taken = await _attach(hotel, blocker, PDF, "занято.pdf")
    stored = len(fake_file_storage.keys())
    copy_files = attachments.copy_attachments

    async def must_not_copy(rows: Iterable[MemoAttachment]) -> list[CopiedAttachment]:
        raise AssertionError("копирование без места под потолком")

    monkeypatch.setattr(service, "copy_attachments", must_not_copy)
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as full:
        await memos_api.create_based_on(hotel.author, source)
    assert full.value.details == _FULL
    assert (await _based_on_count(hotel, source), len(fake_file_storage.keys())) == (0, stored)

    with tenant_context(hotel.tenant_id):
        await memos_api.remove_attachment(hotel.author, blocker, taken)

    async def copy_then_fill(rows: Iterable[MemoAttachment]) -> list[CopiedAttachment]:
        copies = await copy_files(rows)
        await _attach(hotel, blocker, PDF, "пока копировали.pdf")
        return copies

    monkeypatch.setattr(service, "copy_attachments", copy_then_fill)
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as raced:
        await memos_api.create_based_on(hotel.author, source)
    assert raced.value.details == _FULL
    assert (await _based_on_count(hotel, source), len(fake_file_storage.keys())) == (0, stored)
