"""Список гостей группы (spec 0098 §6, spec 0108 §5): загрузка версией, «Что изменилось».
Отметки PMS по строкам и файл для PMS — `rooming_marks.py` и `rooming_export.py`.

«Загрузить список» разбирает файл в памяти песочницей ядра и не сохраняет его; не разобран —
ERR-SALES-004 (422). Замечания проверки загрузку не блокируют. Тот же список, что последняя
версия, — та же версия без новой строки (P-8). При новой версии гость с теми же типом и датами
отметку PMS сохраняет, а загруженный раньше и сменивший даты, тип или имя получает «Поправить
в PMS руками» (`rooming_state.carry_marks`). Запись — `work` в отделе запроса; группа — вид
`group`.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    load_inquiry,
    lock_row,
    not_found,
    require_open,
    sales_config,
)
from hospitality.modules.sales.availability import live_room_lines
from hospitality.modules.sales.group_models import SalesRoomingRow, SalesRoomingVersion
from hospitality.modules.sales.group_schemas import (
    RoomingChange,
    RoomingDiff,
    RoomingRemark,
    RoomingRowRead,
    RoomingVersionRead,
)
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.rooming_parse import (
    ParsedList,
    RoomingFileError,
    match_versions,
    parse_rooming,
)
from hospitality.modules.sales.rooming_state import carry_marks
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.file_sandbox import read_table_isolated
from hospitality.platform.file_table import TableError
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

ERR_SALES_ROOMING_UNREADABLE: Final = "ERR-SALES-004"


def rooming_unreadable(reason: str) -> AppError:
    return AppError(
        code=ERR_SALES_ROOMING_UNREADABLE,
        message=f"Guest list file is not readable: {reason}",
        status_code=422,
    )


def require_group(row: SalesInquiry) -> None:
    if row.kind is not InquiryKind.GROUP:
        raise invalid_transition("Only a group has a guest list and a sheet")


async def rooms_planned(session: AsyncSession, row: SalesInquiry) -> int | None:
    """Номеров по расчёту: наибольшее за ночь по строкам «живой» версии, иначе шапка."""
    lines = [line for line in await live_room_lines(session, row.id) if line.check_in]
    if not lines:
        return row.rooms_count
    nights = {
        night
        for line in lines
        if line.check_in is not None and line.check_out is not None
        for night in range(line.check_in.toordinal(), line.check_out.toordinal())
    }
    return max(
        (
            sum(
                line.rooms or 0
                for line in lines
                if line.check_in is not None
                and line.check_out is not None
                and line.check_in.toordinal() <= night < line.check_out.toordinal()
            )
            for night in nights
        ),
        default=row.rooms_count,
    )


async def upload_rooming(
    actor: SalesActor, inquiry_id: uuid.UUID, data: bytes
) -> RoomingVersionRead:
    """«Загрузить список»: новая версия или та же, если список не изменился."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_group(row)
        require_open(row)
    try:
        table = await read_table_isolated(data)
    except TableError as error:
        raise rooming_unreadable(error.problem.value) from None
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_open(row)
        try:
            parsed = parse_rooming(
                table,
                group_check_in=row.check_in,
                group_check_out=row.check_out,
                rooms_planned=await rooms_planned(session, row),
            )
        except RoomingFileError as error:
            raise rooming_unreadable(str(error)) from None
        latest = await latest_version(session, row.id)
        if latest is not None and latest.content_hash == parsed.content_hash:
            return (await version_read(session, latest)).model_copy(update={"created": False})
        version = await _insert(session, actor, row, parsed, latest)
        read = await version_read(session, version)
    logger.info(
        "sales.rooming_uploaded",
        inquiry_id=str(inquiry_id),
        version=read.version,
        rows=read.rows_count,
        remarks=len(read.remarks),
        **acting(actor, row.department),
    )
    return read


async def _insert(
    session: AsyncSession,
    actor: SalesActor,
    inquiry: SalesInquiry,
    parsed: ParsedList,
    latest: SalesRoomingVersion | None,
) -> SalesRoomingVersion:
    version = SalesRoomingVersion(
        inquiry_id=inquiry.id,
        version=(latest.version + 1) if latest is not None else 1,
        content_hash=parsed.content_hash,
        rows_count=len(parsed.rows),
        rooms_count=parsed.rooms_count,
        remarks=[remark.model_dump(mode="json") for remark in parsed.remarks],
        created_by_user_id=actor.user_id,
    )
    session.add(version)
    await session.flush()
    rows = [
        SalesRoomingRow(
            id=uuid.uuid4(),
            version_id=version.id,
            line=item.line,
            last_name=item.last_name,
            first_name=item.first_name,
            room_type=item.room_type,
            check_in=item.check_in,
            check_out=item.check_out,
            roommate=item.roommate,
            note=item.note,
        )
        for item in parsed.rows
    ]
    carry_marks(await rows_by_version(session, inquiry.id), rows)
    session.add_all(rows)
    await session.flush()
    return version


async def latest_version(
    session: AsyncSession, inquiry_id: uuid.UUID
) -> SalesRoomingVersion | None:
    return await session.scalar(
        select(SalesRoomingVersion)
        .where(SalesRoomingVersion.inquiry_id == inquiry_id)
        .order_by(SalesRoomingVersion.version.desc())
        .limit(1)
    )


async def version_numbers(session: AsyncSession, inquiry_id: uuid.UUID) -> list[int]:
    return list(
        await session.scalars(
            select(SalesRoomingVersion.version)
            .where(SalesRoomingVersion.inquiry_id == inquiry_id)
            .order_by(SalesRoomingVersion.version.desc())
        )
    )


async def version_rows(session: AsyncSession, version_id: uuid.UUID) -> list[SalesRoomingRow]:
    return list(
        await session.scalars(
            select(SalesRoomingRow)
            .where(SalesRoomingRow.version_id == version_id)
            .order_by(SalesRoomingRow.line)
        )
    )


async def rows_by_version(
    session: AsyncSession, inquiry_id: uuid.UUID
) -> list[list[SalesRoomingRow]]:
    """Строки всех версий списка, от первой к последней; версия без строк — без места здесь."""
    rows = await session.execute(
        select(SalesRoomingVersion.version, SalesRoomingRow)
        .join(SalesRoomingRow, SalesRoomingRow.version_id == SalesRoomingVersion.id)
        .where(SalesRoomingVersion.inquiry_id == inquiry_id)
        .order_by(SalesRoomingVersion.version, SalesRoomingRow.line)
    )
    versions: dict[int, list[SalesRoomingRow]] = {}
    for number, row in rows.all():
        versions.setdefault(number, []).append(row)
    return list(versions.values())


async def version_read(session: AsyncSession, version: SalesRoomingVersion) -> RoomingVersionRead:
    rows = await version_rows(session, version.id)
    return RoomingVersionRead(
        id=version.id,
        inquiry_id=version.inquiry_id,
        version=version.version,
        rows_count=version.rows_count,
        rooms_count=version.rooms_count,
        remarks=[RoomingRemark.model_validate(item) for item in version.remarks],
        created_at=version.created_at,
        created_by_user_id=version.created_by_user_id,
        rows=[RoomingRowRead.model_validate(item) for item in rows],
    )


async def _version(
    session: AsyncSession, inquiry_id: uuid.UUID, number: int
) -> SalesRoomingVersion | None:
    return await session.scalar(
        select(SalesRoomingVersion).where(
            SalesRoomingVersion.inquiry_id == inquiry_id, SalesRoomingVersion.version == number
        )
    )


async def diff_versions(
    session: AsyncSession, inquiry_id: uuid.UUID, version: int, against: int | None = None
) -> RoomingDiff | None:
    """«Что изменилось» версии против `against` (по умолчанию — предыдущей); нет версии — None.
    Первая версия против пустого списка — все гости добавлены."""
    new = await _version(session, inquiry_id, version)
    if new is None:
        return None
    against = against if against is not None else (version - 1 if version > 1 else None)
    old = await _version(session, inquiry_id, against) if against is not None else None
    old_rows = await version_rows(session, old.id) if old is not None else []
    found = match_versions(old_rows, await version_rows(session, new.id))
    items = [
        *(RoomingChange(kind="added", before=None, after=_read(row)) for row in found.added),
        *(RoomingChange(kind="removed", before=_read(row), after=None) for row in found.removed),
        *(
            RoomingChange(kind="replaced", before=_read(a), after=_read(b))
            for a, b in found.replaced
        ),
        *(RoomingChange(kind="changed", before=_read(a), after=_read(b)) for a, b in found.changed),
    ]
    return RoomingDiff(
        version=version,
        against=old.version if old is not None else None,
        added=len(found.added),
        removed=len(found.removed),
        replaced=len(found.replaced),
        changed=len(found.changed),
        items=items,
    )


def _read(row: SalesRoomingRow) -> RoomingRowRead:
    return RoomingRowRead.model_validate(row)


async def get_rooming_diff(
    actor: SalesActor, inquiry_id: uuid.UUID, version: int, against: int | None = None
) -> RoomingDiff:
    """«Что изменилось» между двумя версиями списка; нет такой версии — 001."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        require_group(row)
        diff = await diff_versions(session, row.id, version, against)
        if diff is None or (against is not None and diff.against != against):
            raise not_found("Guest list version")
    return diff
