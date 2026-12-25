"""«Скачать для Opera» — список гостей группы файлом для импорта в PMS (spec 0100 §2, #1521).

Файл собирает адаптер PMS (`PmsPort.render_rooming_list`) из строк, которых в PMS ещё нет
(`rooming_compose.py`); импортирует его менеджер и отмечает результат по строкам
(`rooming_marks.py`). Код блока — значение шага «Придержка в Opera». Рядом — памятка «Поправить
в PMS руками»: заменённые, сменившие даты или тип, убранные и подселение к тем, кто уже в PMS.

В файле имена гостей: скачивает тот, кто ведёт запрос и у кого есть `export_pd`; строка журнала
выгрузок (`exports.record_export`) — до файла. Файл не хранится: собран, отдан, забыт. Не
собрать — 409 ERR-SALES-081, причина — ключом; в тексте и логе имён нет, только число строк.
"""

from __future__ import annotations

import enum
import uuid
from typing import Final, Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    load_inquiry,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.exports import record_export
from hospitality.modules.sales.group_models import SalesRoomingVersion
from hospitality.modules.sales.group_schemas import RoomingRowRead
from hospitality.modules.sales.handover_schemas import ExportKind
from hospitality.modules.sales.models import SalesInquiry, SalesMilestone
from hospitality.modules.sales.rooming import (
    latest_version,
    require_group,
    rows_by_version,
    version_rows,
)
from hospitality.modules.sales.rooming_compose import (
    ComposedRooming,
    compose_rooming,
    manual_rows,
)
from hospitality.modules.sales.rooming_parse import name_key, same_guest
from hospitality.modules.sales.rooming_state import pms_state
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import MilestoneKey
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_rooming_file
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms import get_pms
from hospitality.shared.ports.pms_rooming import is_block_code

logger = get_logger(module=__name__)

ERR_SALES_ROOMING_FILE_REFUSED: Final = "ERR-SALES-081"


class RoomingFileProblem(enum.StrEnum):
    """Почему файла для PMS сейчас нет."""

    NO_LIST = "no_list"  # список гостей не загружен
    NO_BLOCK = "no_block"  # код блока не вписан
    BAD_BLOCK = "bad_block"  # значение шага не похоже на код блока
    NOTHING_NEW = "nothing_new"  # все гости уже в PMS или их строки PMS не примет


class PmsFix(BaseModel):
    """Строка памятки «Поправить в PMS руками».

    `replaced` — вместо `before` приезжает `after`; `changed` — у гостя другие даты или тип;
    `fix` — так отметил менеджер, данные те же; `removed` — `before` убрать; `share` — `after`
    подселить к `before`, он уже в PMS. `row_id` — какой строке ставить отметку, когда
    исправлено; у `share` её нет — гость отмечается обычной «В PMS» после загрузки."""

    kind: Literal["replaced", "changed", "fix", "removed", "share"]
    before: RoomingRowRead
    after: RoomingRowRead | None
    row_id: uuid.UUID | None


class RoomingFileState(BaseModel):
    """Что карточке показать у «Скачать для Opera»: сколько гостей в файле из списка, кого
    в нём нет и почему, памятка. `training` — у PMS учебный адаптер."""

    problem: RoomingFileProblem | None
    export_allowed: bool
    block_code: str | None
    guests: int
    listed: int
    skipped_lines: list[int]
    plain_types: list[str]
    fixes: list[PmsFix]
    training: bool


async def _block_code(session: AsyncSession, inquiry_id: uuid.UUID) -> str | None:
    value = await session.scalar(
        select(SalesMilestone.value).where(
            SalesMilestone.inquiry_id == inquiry_id,
            SalesMilestone.key == MilestoneKey.OPERA_BLOCK.value,
        )
    )
    return (value or "").strip() or None


async def _compose(
    session: AsyncSession, row: SalesInquiry
) -> tuple[SalesRoomingVersion | None, ComposedRooming, str | None, RoomingFileProblem | None]:
    version = await latest_version(session, row.id)
    rows = await version_rows(session, version.id) if version is not None else []
    composed = compose_rooming(version.version if version is not None else 0, rows)
    block_code = await _block_code(session, row.id)
    problem = None
    if not rows:
        problem = RoomingFileProblem.NO_LIST
    elif block_code is None:
        problem = RoomingFileProblem.NO_BLOCK
    elif not is_block_code(block_code):
        problem = RoomingFileProblem.BAD_BLOCK
    elif not composed.rows:
        problem = RoomingFileProblem.NOTHING_NEW
    return version, composed, block_code, problem


async def _fixes(
    session: AsyncSession, inquiry_id: uuid.UUID, composed: ComposedRooming
) -> list[PmsFix]:
    versions = await rows_by_version(session, inquiry_id)
    if not versions:
        return []
    state = pms_state(versions)
    read = RoomingRowRead.model_validate
    fixes = [
        PmsFix(
            kind="fix"
            if same_guest(before, after)
            else ("changed" if name_key(before) == name_key(after) else "replaced"),
            before=read(before),
            after=read(after),
            row_id=after.id,
        )
        for before, after in manual_rows(versions[-1], state.guests)
    ]
    fixes += [
        PmsFix(kind="removed", before=read(item.row), after=None, row_id=item.row.id)
        for item in state.gone
    ]
    fixes += [
        PmsFix(kind="share", before=read(held), after=read(new), row_id=None)
        for new, held in composed.joins
    ]
    return fixes


async def rooming_file_state(actor: SalesActor, inquiry_id: uuid.UUID) -> RoomingFileState:
    """Для карточки группы: можно ли скачать файл и что поправить руками."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        require_group(row)
        version, composed, block_code, problem = await _compose(session, row)
        fixes = await _fixes(session, row.id, composed)
        department = row.department
    return RoomingFileState(
        problem=problem,
        export_allowed=actor.can(SalesPermission.EXPORT_PD, department),
        block_code=block_code,
        guests=len(composed.rows),
        listed=version.rows_count if version is not None else 0,
        skipped_lines=list(composed.skipped_lines),
        plain_types=list(composed.plain_types),
        fixes=fixes,
        training=get_pms().backend == "fake",
    )


async def export_rooming_file(actor: SalesActor, inquiry_id: uuid.UUID) -> ExportFile:
    """«Скачать для Opera»: строки последней версии, которых в PMS ещё нет."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require(actor, SalesPermission.EXPORT_PD, row.department)
        require_group(row)
        require_open(row)
        version, composed, block_code, problem = await _compose(session, row)
        department = row.department
    if problem is not None or version is None or block_code is None:
        record_sales_rooming_file("refused")
        raise AppError(
            code=ERR_SALES_ROOMING_FILE_REFUSED,
            message=f"Guest list file not composed: {problem}",
            status_code=409,
        )
    # Список гостей файлом: `export_pd` и строка журнала — до файла, отказ ничего не отдаёт.
    await record_export(actor, ExportKind.GUESTS, len(composed.rows), department=department)
    exported = await get_pms().render_rooming_list(block_code, composed.rows)
    record_sales_rooming_file("exported")
    logger.info(
        "sales.rooming_file_exported",
        inquiry_id=str(inquiry_id),
        version=version.version,
        rows=len(composed.rows),
        skipped=len(composed.skipped_lines),
        **acting(actor, department, SalesPermission.EXPORT_PD),
    )
    return exported
