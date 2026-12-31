"""Вложения служебной записки (spec 0077 §5.2, #1369): прикрепить, убрать, прочитать,
скопировать «на основе» и подписываемая сумма каждого файла. Файлы новой редакции отправленной
записки (spec 0095 §5.2) — `revision_files.py`.

Файл принимает канон `platform/files.py` (назначение `memo_attachment`): песочница,
антивирус для документов, WebP без метаданных у фото, шифрование. Модуль держит id
строки `uploaded_files`, место в «Приложениях» и имя — шифртекстом; в `uploaded_files`
лежит нейтральное «вложение.<расширение>». Прикрепляет и убирает только автор и только
в черновике записки (у объяснительной вложений нет); приём держит флаг отеля
`memo_attachments_enabled` — уже приложенные файлы читаются и подписываются и без него.

Подписывается сумма байтов, прочитанных из хранилища при каждом расчёте хэша
(`read_attachments`), а не сумма из строки `uploaded_files`: подмену файла на томе тем,
у кого есть ключ шифрования, сумма из строки не поймала бы. Хранилище не отдало файл —
коды узла (ERR-FILES-005, -006): ни карточка, ни подтверждение без проверки вложений не
проходят. Порядок «файл, потом строка», как у фото требования (`demands.py`). В логах —
id, место, тип и размер, без имён (§8).

Потолок (sec#62): вложений во всех неотправленных записях автора — не больше
`UNSENT_MAX_BYTES`: черновики и отозванные черновики живут до срока (§8), а их число ничем не
ограничено. Прикрепление проверяет право, флаг и место до чтения тела (`check_attach`) и ещё
раз — под блокировкой черновиков автора: две вкладки разом не пройдут потолок вдвоём. Копии
«на основе» проходят тот же потолок (`check_unsent_room`, sec#63): до копирования и ещё раз
под той же блокировкой.

Вложение-основание (#1593): «Денежную записку» (отметка автора) и «Возврат депозита» без
хотя бы одного файла не отправить — `require_basis`, пока у отеля включён приём: без него
приложить нечем, и записку на возврат не отправить было бы вовсе.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    invalid_input,
    load_visible,
    not_found,
    require_author,
)
from hospitality.modules.memos.attachment_schemas import (
    MAX_ATTACHMENTS,
    UNSENT_MAX_BYTES,
    AttachedFile,
    MemoAttachmentRead,
    PrintedAttachment,
)
from hospitality.modules.memos.codec import attachment_name, seal_attachment_name
from hospitality.modules.memos.deposit import is_deposit
from hospitality.modules.memos.editions import attachment_order, revision_rows
from hospitality.modules.memos.models import Memo, MemoAttachment, MemoKind, MemoStatus
from hospitality.modules.memos.revision_models import MemoRevision
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.files import (
    ERR_FILE_NOT_FOUND,
    ERR_FILE_STORAGE,
    FilePurpose,
    StoredFile,
    clean_original_name,
    copy_file,
    delete_file,
    read_file,
    store_upload,
)
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Имя в `uploaded_files`: настоящее — шифртекстом в строке модуля (§5.2).
NEUTRAL_NAME: Final = "вложение"


def too_many_attachments() -> AppError:
    return AppError(
        code=VALIDATION_ERROR_CODE,
        message=f"К записке можно прикрепить не больше {MAX_ATTACHMENTS} файлов.",
        status_code=422,
        details=[{"field": "file", "reason": "too_many_attachments"}],
    )


def _unsent_full() -> AppError:
    return AppError(
        code=VALIDATION_ERROR_CODE,
        message=(
            f"В неотправленных записках уже {UNSENT_MAX_BYTES // (1024 * 1024)} МБ вложений — "
            "больше не прикрепить. Уберите файлы из старых черновиков или отправьте их."
        ),
        status_code=422,
        details=[{"field": "file", "reason": "unsent_attachments_full"}],
    )


async def _unsent_bytes(session: AsyncSession, staff: StaffContext, *, lock: bool) -> int:
    """Сумма вложений неотправленных записей автора и файлов, приложенных им к ещё не сданным
    редакциям чужих (spec 0095 §5.2); с `lock` — сначала блокировка его
    черновиков по порядку id (порядок один у всех — две вкладки не встанут друг на друге)."""
    if lock:
        drafts = select(Memo.id).where(
            Memo.author_id == staff.user_id, Memo.status == MemoStatus.DRAFT
        )
        await session.scalars(drafts.order_by(Memo.id).with_for_update())
    unsent = select(Memo.id).where(Memo.author_id == staff.user_id, Memo.sent_at.is_(None))
    total = await session.scalar(
        select(func.coalesce(func.sum(MemoAttachment.size_bytes), 0)).where(
            or_(MemoAttachment.memo_id.in_(unsent), MemoAttachment.staged_by_id == staff.user_id)
        )
    )
    return int(total or 0)


async def check_unsent_room(
    session: AsyncSession, staff: StaffContext, adding: int, *, lock: bool
) -> None:
    """Войдут ли ещё `adding` байт в потолок неотправленных автора; нет —
    `unsent_attachments_full`. С `lock` — под блокировкой его черновиков, как `attach_file`."""
    if adding and await _unsent_bytes(session, staff, lock=lock) + adding > UNSENT_MAX_BYTES:
        raise _unsent_full()


async def attachment_rows(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MemoAttachment]]:
    """Строки вложений записок по id — всех редакций (spec 0095 §5.2): с редакции 1, внутри —
    в порядке «Приложений». Файлов, приложенных к ещё не сданной редакции, здесь нет."""
    found: dict[uuid.UUID, list[MemoAttachment]] = {memo_id: [] for memo_id in memo_ids}
    if found:
        for row in await session.scalars(
            select(MemoAttachment)
            .where(MemoAttachment.memo_id.in_(found), MemoAttachment.staged_by_id.is_(None))
            .order_by(MemoAttachment.revision, MemoAttachment.position)
        ):
            found[row.memo_id].append(row)
    return found


async def latest_attachment_rows(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MemoAttachment]]:
    """Строки вложений последней редакции записок — в порядке её «Приложений»."""
    rows = await attachment_rows(session, memo_ids)
    revisions = await revision_rows(session, rows)
    found: dict[uuid.UUID, list[MemoAttachment]] = {}
    for memo_id, files in rows.items():
        order = attachment_order((row.id for row in files if row.revision == 1), revisions[memo_id])
        by_id = {row.id: row for row in files}
        found[memo_id] = [by_id[file_id] for file_id in order[max(order)] if file_id in by_id]
    return found


async def attachment_counts(
    session: AsyncSession, memo_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Сколько вложений у записок по id — скрепка реестра (§5): у последней редакции, файлы не
    читаются; записок без вложений в ответе нет."""
    ids = list(memo_ids)
    counted = await session.execute(
        select(MemoAttachment.memo_id, func.count())
        .where(
            MemoAttachment.memo_id.in_(ids),
            MemoAttachment.staged_by_id.is_(None),
            MemoAttachment.revision == 1,
        )
        .group_by(MemoAttachment.memo_id)
    )
    counts = {memo_id: count for memo_id, count in counted}
    changed = await session.execute(
        select(MemoRevision.memo_id, func.cardinality(MemoRevision.attachment_ids))
        .where(MemoRevision.memo_id.in_(ids), MemoRevision.attachment_ids.is_not(None))
        .order_by(MemoRevision.number)
    )
    counts.update({memo_id: count for memo_id, count in changed})
    return {memo_id: count for memo_id, count in counts.items() if count}


async def attachment_file(attachment_id: uuid.UUID, file_id: uuid.UUID) -> StoredFile:
    """Файл вложения из хранилища. Строка есть, а файла нет — хранилище потеряло данные:
    ERR-FILES-006, как у узла, а не «не найден»."""
    try:
        return await read_file(file_id)
    except AppError as exc:
        if exc.code != ERR_FILE_NOT_FOUND:
            raise
        logger.warning("memo_attachment_file_missing", attachment_id=str(attachment_id))
        raise AppError(
            code=ERR_FILE_STORAGE, message="Файлы сейчас недоступны.", status_code=503
        ) from exc


async def read_attachments(rows: Iterable[MemoAttachment]) -> list[MemoAttachmentRead]:
    """Вложения с суммой прочитанных байтов — по одному файлу в памяти."""
    read: list[MemoAttachmentRead] = []
    for row in sorted(rows, key=lambda item: (item.revision, item.position)):
        stored = await attachment_file(row.id, row.file_id)
        read.append(
            MemoAttachmentRead(
                id=row.id,
                position=row.position,
                revision=row.revision,
                name=attachment_name(row),
                content_type=stored.meta.content_type,
                size_bytes=len(stored.data),
                sha256=hashlib.sha256(stored.data).hexdigest(),
            )
        )
    return read


async def memo_attachments(session: AsyncSession, memo: Memo) -> list[MemoAttachmentRead]:
    """Файлы всех редакций одной записки для расчёта хэша — в транзакции вызывающего; какие из
    них чьи «Приложения», знает `editions.py`."""
    return await read_attachments((await attachment_rows(session, [memo.id]))[memo.id])


def require_basis(memo: Memo, config: TenantConfig, attachments: list[MemoAttachmentRead]) -> None:
    """Отправка денежной записки и «Возврата депозита» без вложения-основания — ERR-PLATFORM-002
    `basis_required` (поле `attachments`); приём вложений у отеля выключен — требования нет."""
    needs_basis = memo.monetary or is_deposit(memo)
    if config.memo_attachments_enabled and needs_basis and not attachments:
        raise invalid_input("attachments", "basis_required")


async def _own_draft(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool
) -> tuple[Memo, list[MemoAttachment]]:
    memo, _ = await load_visible(session, staff, memo_id, lock=lock)
    require_author(memo, staff, MemoStatus.DRAFT)
    if memo.kind is not MemoKind.MEMO:  # у объяснительной вложений нет (§5.2)
        raise not_found()
    return memo, (await attachment_rows(session, [memo.id]))[memo.id]


async def _accepting(tenant_id: uuid.UUID) -> bool:
    async with platform_session_scope() as session:
        return (await load_tenant_config(session, tenant_id)).memo_attachments_enabled


async def check_attach(staff: StaffContext, memo_id: uuid.UUID) -> None:
    """Можно ли прикрепить файл к этому черновику — до чтения тела запроса (sec#62): флаг
    приёма выключен, чужая запись или объяснительная — ERR-MEMO-001; не черновик —
    ERR-MEMO-002; шестой — `too_many_attachments`; потолок неотправленных —
    `unsent_attachments_full` (оба — ERR-PLATFORM-002)."""
    if not await _accepting(staff.tenant_id):
        raise not_found()
    async with session_scope() as session:
        _, rows = await _own_draft(session, staff, memo_id, lock=False)
        used = await _unsent_bytes(session, staff, lock=False)
    if len(rows) >= MAX_ATTACHMENTS:
        raise too_many_attachments()
    if used >= UNSENT_MAX_BYTES:
        raise _unsent_full()


async def attach_file(
    staff: StaffContext, memo_id: uuid.UUID, data: bytes, original_name: str
) -> AttachedFile:
    """Прикрепить файл к своему черновику записки — следующим в «Приложениях»; ответ —
    строка черновика для экрана.

    Права, статус, место и потолок неотправленных (`check_attach`) проверяются до песочницы
    и ещё раз под блокировкой черновиков автора с размером сохранённого файла: шестой файл
    (две вкладки) — `too_many_attachments`, сверх потолка — `unsent_attachments_full`.
    Негодный файл — ERR-FILES-001…003, 007; упала запись строки или потолок — файл
    удаляется тут же. Флаг приёма выключен — ERR-MEMO-001, как выключенный раздел."""
    await check_attach(staff, memo_id)
    meta = await store_upload(
        FilePurpose.MEMO_ATTACHMENT, data, NEUTRAL_NAME, uploaded_by_user_id=staff.user_id
    )
    name = clean_original_name(original_name, PurePosixPath(meta.original_name).suffix[1:])
    row = MemoAttachment(id=uuid.uuid4(), file_id=meta.id, size_bytes=meta.size_bytes)
    try:
        async with session_scope() as session:
            used = await _unsent_bytes(session, staff, lock=True)
            memo, rows = await _own_draft(session, staff, memo_id, lock=True)
            if len(rows) >= MAX_ATTACHMENTS:
                raise too_many_attachments()
            if used + meta.size_bytes > UNSENT_MAX_BYTES:
                raise _unsent_full()
            row.tenant_id, row.memo_id, row.position = memo.tenant_id, memo.id, len(rows) + 1
            row.name_ciphertext = seal_attachment_name(row, name)
            session.add(row)
            memo.updated_at = utc_now()
    except BaseException:
        await delete_file_quietly(meta.id)
        raise
    logger.info(
        "memo_attachment_added",
        memo_id=str(memo_id),
        attachment_id=str(row.id),
        position=row.position,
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


async def remove_attachment(
    staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID
) -> None:
    """«Убрать» — файл удаляется сразу, следующие сдвигаются на место выше. Хранилище
    недоступно — ERR-FILES-006, вложение остаётся целым, повтор доделает."""
    async with session_scope() as session:
        memo, rows = await _own_draft(session, staff, memo_id, lock=True)
        target = next((row for row in rows if row.id == attachment_id), None)
        if target is None:
            raise not_found()
        try:
            await delete_file(target.file_id)
        except AppError as exc:  # файла уже нет — прошлая попытка удалила его, а строку нет
            if exc.code != ERR_FILE_NOT_FOUND:
                raise
        await session.delete(target)
        await session.flush()
        # По одной строке снизу вверх: уникальность места проверяется на каждой.
        for row in rows:
            if row.position > target.position:
                row.position -= 1
                await session.flush()
        memo.updated_at = utc_now()
    logger.info("memo_attachment_removed", memo_id=str(memo_id), attachment_id=str(attachment_id))


async def read_attachment(
    staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID
) -> StoredFile:
    """Файл вложения участнику записки (как карточку, §3.5) с настоящим именем для
    скачивания — выдача `files.file_response`; иначе ERR-MEMO-001."""
    _, _, stored = await _visible_file(staff, memo_id, attachment_id)
    return stored


async def read_attachment_to_print(
    staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID
) -> PrintedAttachment:
    """То же вложение с номером записки и местом в «Приложениях» — для печати (§5.2). Право —
    как у `read_attachment`; у черновика номера нет и печати нет — ERR-MEMO-001."""
    memo, row, stored = await _visible_file(staff, memo_id, attachment_id)
    if memo.number is None or row.staged_by_id is not None:
        raise not_found()
    async with session_scope() as session:
        rows = (await attachment_rows(session, [memo.id]))[memo.id]
        revisions = (await revision_rows(session, [memo.id]))[memo.id]
    order = attachment_order((item.id for item in rows if item.revision == 1), revisions)
    # Место — в последней из редакций, где файл есть: убранный печатается с прежним номером.
    last = max((number for number, ids in order.items() if row.id in ids), default=None)
    if last is None:
        raise not_found()
    return PrintedAttachment(
        memo_number=memo.number,
        position=order[last].index(row.id) + 1,
        replaced_in=None if last == max(order) else min(n for n in order if n > last),
        file=stored,
    )


async def _visible_file(
    staff: StaffContext, memo_id: uuid.UUID, attachment_id: uuid.UUID
) -> tuple[Memo, MemoAttachment, StoredFile]:
    async with session_scope() as session:
        memo, _ = await load_visible(session, staff, memo_id)
        row = await session.scalar(
            select(MemoAttachment).where(
                MemoAttachment.id == attachment_id, MemoAttachment.memo_id == memo.id
            )
        )
        # Файл к ещё не сданной редакции видит только тот, кто его приложил (spec 0095 §5.2).
        if row is None or row.staged_by_id not in (None, staff.user_id):
            raise not_found()
        name = attachment_name(row)
    stored = await read_file(row.file_id)
    meta = stored.meta.model_copy(update={"original_name": name})
    return memo, row, StoredFile(meta=meta, data=stored.data)


@dataclass(frozen=True)
class CopiedAttachment:
    """Копия файла вложения для записки «на основе» — строку пишет вызывающий."""

    position: int
    name: str
    size_bytes: int
    file_id: uuid.UUID


async def copy_attachments(rows: Iterable[MemoAttachment]) -> list[CopiedAttachment]:
    """Файлы вложений байт в байт под новыми ключами (`files.copy_file`): новая записка
    несёт тот же файл, что возвращённая, и удаление одной по сроку не трогает другую.
    Не скопировался один — уже скопированные удаляются, ошибка уходит вызывающему."""
    copies: list[CopiedAttachment] = []
    try:
        for place, row in enumerate(rows, start=1):
            meta = await copy_file(row.file_id)
            copies.append(CopiedAttachment(place, attachment_name(row), row.size_bytes, meta.id))
    except BaseException:
        await delete_copies(copies)
        raise
    return copies


def copied_rows(memo: Memo, copies: Iterable[CopiedAttachment]) -> list[MemoAttachment]:
    """Строки копий — вложения редакции 1 новой записки."""
    rows: list[MemoAttachment] = []
    for copy in copies:
        row = MemoAttachment(
            id=uuid.uuid4(),
            tenant_id=memo.tenant_id,
            memo_id=memo.id,
            position=copy.position,
            file_id=copy.file_id,
            size_bytes=copy.size_bytes,
        )
        row.name_ciphertext = seal_attachment_name(row, copy.name)
        rows.append(row)
    return rows


async def delete_copies(copies: Iterable[CopiedAttachment]) -> None:
    for copy in copies:
        await delete_file_quietly(copy.file_id)


async def delete_file_quietly(file_id: uuid.UUID) -> bool:
    """Удалить файл вложения; вернуть, удалён ли (или его уже нет). Не удалилось — WARNING,
    а не исключение поверх исходного (канон `demands.delete_photo_quietly`)."""
    try:
        await delete_file(file_id)
    except AppError as exc:
        if exc.code == ERR_FILE_NOT_FOUND:
            return True
        logger.warning("memo_attachment_cleanup_failed", file_id=str(file_id), error_code=exc.code)
        return False
    except Exception:
        logger.warning("memo_attachment_cleanup_failed", file_id=str(file_id), exc_info=True)
        return False
    return True
