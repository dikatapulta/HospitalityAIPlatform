"""Выгрузка архива за период с отбором — рабочая копия хранителя (spec 0088 §3.1, #1396).

Правило файла месяца без второго пути: то же право (`archive.require_keeper`), то же
подтверждение (`staff_confirm`, предмет — отель, даты и отбор), тот же файл и та же строка
журнала (`archive.export_archive`); другой только набор записок. В файл идут записки,
завершённые с первой по последнюю дату отеля включительно, — по правилу
`access.archived_at`, — под отбор:
- служба — службы автора в «Сотрудниках» на день выгрузки, у ушедшего — последние;
  у записки своего поля службы нет, а у менеджера служб нет — его записки только без
  отбора по службе;
- вид — ключ шаблона или свободная форма; статус — один из статусов завершённой.

«Не завершены» — отправленные за эти даты под тот же отбор службы и вида. Последняя дата —
не позже сегодняшней по поясу отеля. Записок нет или вложений больше
`MAX_SELECTION_ATTACHMENT_BYTES` — отказ до подтверждения (ERR-PLATFORM-002, `empty`,
`too_large`): файл собирается в памяти процесса (§5). Выгрузка — только с флагом отеля
`memo_archive_selection_enabled` (допсоглашение № 1), иначе `disabled`.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import invalid_input
from hospitality.modules.memos.archive import (
    ArchiveBuilder,
    export_archive,
    local_midnight,
    require_keeper,
)
from hospitality.modules.memos.archive_read import (
    UNFINISHED_STATUSES,
    ArchiveScope,
    completed_in,
)
from hospitality.modules.memos.codec import selection_subject
from hospitality.modules.memos.exports import read_exports
from hospitality.modules.memos.models import Memo, MemoArchiveExport, MemoAttachment, MemoKind
from hospitality.modules.memos.schemas import (
    ArchiveExportDetail,
    ArchiveFile,
    PasskeyAnswer,
    PasswordAnswer,
)
from hospitality.modules.memos.selection_schemas import (
    FREE_FORM_TEMPLATE,
    MAX_SELECTION_ATTACHMENT_BYTES,
    ArchiveSelection,
)
from hospitality.modules.memos.service import hotel_config
from hospitality.platform.staff_confirm import ConfirmationRequest, begin_confirmation
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def list_selection_exports(staff: StaffContext) -> list[ArchiveExportDetail]:
    """Прошлые выгрузки за период во вкладке хранителя — новые сверху, с отбором (§5)."""
    await require_keeper(staff)
    async with session_scope() as session:
        rows = list(
            await session.scalars(
                select(MemoArchiveExport)
                .where(MemoArchiveExport.selection.is_not(None))
                .order_by(MemoArchiveExport.exported_at.desc())
            )
        )
    return await read_exports(rows)


async def begin_selection(staff: StaffContext, selection: ArchiveSelection) -> ConfirmationRequest:
    """Окно подтверждения выгрузки: хранитель, даты и непустой отбор — до вызова.

    Не хранителю — ERR-AUTH-003; последняя дата позже сегодняшней (`end`, `in_future`),
    записок нет (`empty`) или файл слишком велик (`too_large`) — ERR-PLATFORM-002."""
    await require_keeper(staff)
    await _checked_scope(staff, selection)
    return await begin_confirmation(staff, selection_subject(staff.tenant_id, selection))


async def complete_selection(
    staff: StaffContext,
    selection: ArchiveSelection,
    answer: PasskeyAnswer | PasswordAnswer,
    build: ArchiveBuilder,
) -> ArchiveFile:
    """Принять подтверждение, собрать выгрузку и записать её в журнал — как месяц (§5)."""
    access = await require_keeper(staff)
    scope = await _checked_scope(staff, selection)
    return await export_archive(
        staff, access, selection_subject(staff.tenant_id, selection), scope, answer, build
    )


async def _checked_scope(staff: StaffContext, selection: ArchiveSelection) -> ArchiveScope:
    config = await hotel_config(staff.tenant_id)
    if not config.memo_archive_selection_enabled:
        raise invalid_input("selection", "disabled")
    zone = config.tzinfo
    if selection.end > utc_now().astimezone(zone).date():
        raise invalid_input("end", "in_future")
    start = local_midnight(selection.start, zone)
    end = local_midnight(selection.end + timedelta(days=1), zone)
    picked = await _picked(staff, selection)
    status = true() if selection.status is None else Memo.status == selection.status
    scope = ArchiveScope(
        month=selection.start.replace(day=1),
        start=start,
        end=end,
        completed=and_(completed_in(start, end), picked, status),
        unfinished=and_(
            Memo.kind == MemoKind.MEMO,
            Memo.sent_at >= start,
            Memo.sent_at < end,
            Memo.status.in_(UNFINISHED_STATUSES),
            picked,
        ),
        selection=selection,
    )
    async with session_scope() as session:
        count, size = await _measure(session, scope.completed)
    if count == 0:
        raise invalid_input("selection", "empty")
    if size > MAX_SELECTION_ATTACHMENT_BYTES:
        logger.warning("memo_archive_selection_too_large", memos=count, size_bytes=size)
        raise invalid_input("selection", "too_large")
    return scope


async def _picked(staff: StaffContext, selection: ArchiveSelection) -> ColumnElement[bool]:
    """Отбор службы автора и вида записки."""
    conditions: list[ColumnElement[bool]] = []
    if selection.service_key is not None:
        authors = {
            member.user_id
            for member in await list_tenant_members(staff.tenant_id)
            if selection.service_key in member.service_keys
        }
        conditions.append(Memo.author_id.in_(authors))
    if selection.template_key == FREE_FORM_TEMPLATE:
        conditions.append(Memo.template_key.is_(None))
    elif selection.template_key is not None:
        conditions.append(Memo.template_key == selection.template_key)
    return and_(true(), *conditions)


async def _measure(session: AsyncSession, completed: ColumnElement[bool]) -> tuple[int, int]:
    """Сколько записок попадёт в файл и сколько байтов их вложений."""
    count = await session.scalar(select(func.count()).select_from(Memo).where(completed)) or 0
    size = await session.scalar(
        select(func.coalesce(func.sum(MemoAttachment.size_bytes), 0))
        .join(Memo, MemoAttachment.memo_id == Memo.id)
        .where(completed)
    )
    return count, int(size or 0)
