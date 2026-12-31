"""Файлы новой редакции отправленной записки (spec 0095 §5.2, #1957): приложить и убрать до сдачи.

В отправленную записку файл попадает только сдачей редакции (`revising.py`). До неё он «приложен»:
строка `memo_attachments` с `staged_by_id` — видит её и может убрать только тот, кто приложил, в
подписанное и в «Приложения» она не входит, карточка другим её не показывает. Прикладывает тот,
кто вправе сейчас править (`revision_tasks.may_edit`), пока у отеля включён приём вложений; файл
принимает тот же узел и по тем же правилам, что у черновика (`attachments.py`). Приложенный и не
сданный файл считается в потолке неотправленных своего автора, а стирает его проход хранения,
когда записка закрыта или срок черновиков вышел (`retention.py`). В логах — id, тип и размер.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import invalid_input, load_sheet, not_found
from hospitality.modules.memos.attachment_schemas import (
    MAX_ATTACHMENTS,
    MAX_REVISION_FILES,
    AttachedFile,
    StagedFile,
)
from hospitality.modules.memos.attachments import (
    NEUTRAL_NAME,
    attachment_rows,
    check_unsent_room,
    delete_file_quietly,
    too_many_attachments,
)
from hospitality.modules.memos.codec import attachment_name, seal_attachment_name
from hospitality.modules.memos.deposit import is_deposit
from hospitality.modules.memos.models import Memo, MemoAttachment
from hospitality.modules.memos.revision_tasks import may_edit
from hospitality.modules.memos.service import hotel_config
from hospitality.platform.files import (
    ERR_FILE_NOT_FOUND,
    FilePurpose,
    clean_original_name,
    delete_file,
    store_upload,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


def edits_title_and_files(memo: Memo, config: TenantConfig) -> bool:
    """Правятся ли редакцией заголовок и вложения. У «Возврата депозита» — только с флагом
    доработки; у остальных записок доработка сама бывает только с ним (§5.2)."""
    return config.memo_revisions_enabled or not is_deposit(memo)


async def staged_rows(
    session: AsyncSession, memo_id: uuid.UUID, user_id: uuid.UUID
) -> list[MemoAttachment]:
    """Файлы, приложенные сотрудником к ещё не сданной редакции этой записки, — по порядку."""
    rows = await session.scalars(
        select(MemoAttachment)
        .where(MemoAttachment.memo_id == memo_id, MemoAttachment.staged_by_id == user_id)
        .order_by(MemoAttachment.created_at, MemoAttachment.id)
    )
    return list(rows)


def read_staged(rows: Iterable[MemoAttachment]) -> list[StagedFile]:
    """Приложенные файлы для экрана правки."""
    return [
        StagedFile(id=row.id, name=attachment_name(row), size_bytes=row.size_bytes) for row in rows
    ]


async def _editable(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool
) -> tuple[Memo, list[MemoAttachment]]:
    """Записка, которую сотрудник вправе сейчас править, и его приложенные файлы; место ещё
    есть — иначе ERR-PLATFORM-002."""
    config = await hotel_config(staff.tenant_id)
    memo, rows, _ = await load_sheet(session, staff, memo_id, lock=lock)
    may_edit(memo, rows, staff, config)
    if not config.memo_attachments_enabled or not edits_title_and_files(memo, config):
        raise not_found()
    staged = await staged_rows(session, memo.id, staff.user_id)
    if len(staged) >= MAX_ATTACHMENTS:
        raise too_many_attachments()
    added = [r for r in (await attachment_rows(session, [memo.id]))[memo.id] if r.revision > 1]
    if len(added) + len(staged) >= MAX_REVISION_FILES:
        raise invalid_input("file", "too_many_revision_files")
    return memo, staged


async def check_revision_file(staff: StaffContext, memo_id: uuid.UUID) -> None:
    """Можно ли приложить файл к новой редакции — до чтения тела запроса, как `check_attach`:
    не вправе править — ERR-MEMO-001 или -002, приём выключен — ERR-MEMO-001, шестой файл —
    `too_many_attachments`, предел записки — `too_many_revision_files`, потолок неотправленных —
    `unsent_attachments_full`."""
    async with session_scope() as session:
        await _editable(session, staff, memo_id, lock=False)
        await check_unsent_room(session, staff, 1, lock=False)


async def attach_revision_file(
    staff: StaffContext, memo_id: uuid.UUID, data: bytes, original_name: str
) -> AttachedFile:
    """Приложить файл к новой редакции: в записку он войдёт её сдачей. Проверки —
    `check_revision_file` до узла и ещё раз под блокировкой записки, уже с размером
    сохранённого; отказ или упавшая запись строки — файл удаляется тут же."""
    await check_revision_file(staff, memo_id)
    meta = await store_upload(
        FilePurpose.MEMO_ATTACHMENT, data, NEUTRAL_NAME, uploaded_by_user_id=staff.user_id
    )
    name = clean_original_name(original_name, PurePosixPath(meta.original_name).suffix[1:])
    try:
        async with session_scope() as session:
            memo, staged = await _editable(session, staff, memo_id, lock=True)
            await check_unsent_room(session, staff, meta.size_bytes, lock=True)
            row = MemoAttachment(
                id=uuid.uuid4(),
                tenant_id=memo.tenant_id,
                memo_id=memo.id,
                position=len(staged) + 1,
                staged_by_id=staff.user_id,
                file_id=meta.id,
                size_bytes=meta.size_bytes,
            )
            row.name_ciphertext = seal_attachment_name(row, name)
            session.add(row)
    except BaseException:
        await delete_file_quietly(meta.id)
        raise
    logger.info(
        "memo_revision_file_staged",
        memo_id=str(memo_id),
        attachment_id=str(row.id),
        content_type=meta.content_type,
        size_bytes=meta.size_bytes,
    )
    return AttachedFile(
        id=row.id,
        position=row.position,
        name=name,
        content_type=meta.content_type,
        size_bytes=meta.size_bytes,
    )


async def remove_revision_file(
    staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID
) -> None:
    """Убрать свой приложенный и ещё не сданный файл — и тому, чья очередь правки уже прошла.
    Сданный убирает только новая редакция: у прежней он остаётся. Хранилище недоступно —
    ERR-FILES-006, строка остаётся, повтор доделает."""
    async with session_scope() as session:
        memo, _, _ = await load_sheet(session, staff, memo_id, lock=True)
        staged = await staged_rows(session, memo.id, staff.user_id)
        target = next((row for row in staged if row.id == attachment_id), None)
        if target is None:
            raise not_found()
        try:
            await delete_file(target.file_id)
        except AppError as exc:  # файла уже нет — прошлая попытка удалила его, а строку нет
            if exc.code != ERR_FILE_NOT_FOUND:
                raise
        await session.delete(target)
    logger.info(
        "memo_revision_file_removed", memo_id=str(memo_id), attachment_id=str(attachment_id)
    )
