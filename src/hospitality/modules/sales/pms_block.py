"""Блок группы в Opera рядом с запросом (spec 0100 §2, #1522): что предложить и что расходится.

Отметки «Придержка в Opera» нет — программа называет блоки Opera на те же даты, которых не отметил
другой запрос: менеджер узнаёт свой и ставит отметку сам, обычной отметкой шага (P-9). Отметка
есть — её код ищется в последнем отчёте: блока нет; состояние не держит номера
(`pms_hold_statuses`); другие даты; номеров больше или меньше, чем в расчёте; срок снятия раньше
срока придержки запроса. По категориям сверяется, когда у каждой категории расчёта есть код
Opera (`pms_match.RoomTypes`), иначе — общее число.

Программа ничего не меняет ни в запросе, ни в Opera. Закрытый, отказанный и переданный запрос не
сверяется; у уехавшей группы пропавший из отчёта блок — не расхождение. Нет отчёта или отель
Opera не принимает — None. Код блока в логи не идёт: его набирает человек, бывает фамилия.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import hotel_today, load_inquiry, sales_config
from hospitality.modules.sales.availability import live_room_lines
from hospitality.modules.sales.group import deadlines, group_row
from hospitality.modules.sales.group_schemas import DeadlineKey
from hospitality.modules.sales.models import InquiryStatus, SalesInquiry, SalesMilestone
from hospitality.modules.sales.pms_match import (
    HEADER_CATEGORY,
    PlanLine,
    RoomTypes,
    find_block,
    is_hold,
    marked_block_code,
    plan_lines,
    rooms_by_night,
    same_code,
)
from hospitality.modules.sales.pms_report_models import PmsReport
from hospitality.modules.sales.pms_reports import opera_port, report_state
from hospitality.modules.sales.pms_schemas import (
    BlockCheck,
    BlockDifference,
    BlockDifferenceKind,
    BlockRead,
    BlockTypeRow,
)
from hospitality.modules.sales.rooming import require_group
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import MilestoneKey, is_open
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import session_scope
from hospitality.shared.ports.pms_sales import PmsBlock
from hospitality.shared.tenancy import current_tenant_id

# Блоков на одни даты бывает много: менеджеру — ближайшие по числу номеров.
MAX_CANDIDATES: Final = 3


async def block_check(actor: SalesActor, inquiry_id: uuid.UUID) -> BlockCheck | None:
    """Сверка блока открытой группы с последним отчётом Opera; не группа — 002."""
    config = await sales_config(actor)
    rules = config.sales
    pms = opera_port(config)
    snapshot = await pms.fetch_blocks(current_tenant_id()) if pms is not None else None
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        require_group(row)
        if pms is None or snapshot is None or not is_open(row.status):
            return None
        code = await marked_block_code(session, row.id)
        plan = plan_lines(row, await live_room_lines(session, row.id))
        types = RoomTypes(rules, (t.room_type for b in snapshot.blocks for t in b.room_types))
        block = find_block(snapshot, code)
        differences: list[BlockDifference] = []
        candidates: list[PmsBlock] = []
        if code is None:
            candidates = _candidates(
                snapshot.blocks, plan, row, rules, await _codes_elsewhere(session, row.id)
            )
        elif block is None:
            if row.check_out is None or row.check_out >= hotel_today(config):
                differences = [BlockDifference(kind=BlockDifferenceKind.MISSING)]
        else:
            hold = next(
                item.due
                for item in deadlines(row, await group_row(session, row.id), rules)
                if item.key is DeadlineKey.HOLD
            )
            differences = _differences(block, plan, _stay(row, plan), hold, types, rules)
    return BlockCheck(
        report=report_state(PmsReport.BLOCKS, snapshot.taken_at, rules, pms),
        code=code,
        block=_read(block, types) if block is not None else None,
        differences=differences,
        candidates=[_read(item, types) for item in candidates],
        unmatched=[name for name in _unmatched(plan, types) if name != HEADER_CATEGORY]
        if block is not None
        else [],
        rooms_compared=bool(plan),
    )


def _stay(row: SalesInquiry, plan: Sequence[PlanLine]) -> tuple[date, date] | None:
    if plan:
        return min(line.check_in for line in plan), max(line.check_out for line in plan)
    if row.check_in is not None and row.check_out is not None:
        return row.check_in, row.check_out
    return None


def _unmatched(plan: Sequence[PlanLine], types: RoomTypes) -> list[str]:
    names = dict.fromkeys(line.category for line in plan)
    return [name for name in names if not types.knows(name)]


def _differences(
    block: PmsBlock,
    plan: Sequence[PlanLine],
    stay: tuple[date, date] | None,
    hold: date | None,
    types: RoomTypes,
    rules: SalesConfig,
) -> list[BlockDifference]:
    found: list[BlockDifference] = []
    if rules.pms_hold_statuses and not is_hold(block, rules):
        found.append(BlockDifference(kind=BlockDifferenceKind.STATUS))
    if stay is not None and stay != (block.arrival, block.departure):
        found.append(
            BlockDifference(
                kind=BlockDifferenceKind.DATES,
                pms_dates=(block.arrival, block.departure),
                plan_dates=stay,
            )
        )
    found += _room_differences(block, plan, types)
    if block.cutoff is not None and hold is not None and block.cutoff < hold:
        found.append(
            BlockDifference(
                kind=BlockDifferenceKind.CUTOFF, pms_dates=(block.cutoff,), plan_dates=(hold,)
            )
        )
    return found


def _room_differences(
    block: PmsBlock, plan: Sequence[PlanLine], types: RoomTypes
) -> list[BlockDifference]:
    """Номера блока против наибольшего за ночь по расчёту: по категориям или общим числом."""
    nights = rooms_by_night(plan).values()
    if not nights:
        return []
    if _unmatched(plan, types):
        planned = max(sum(cells.values()) for cells in nights)
        held = _rooms(block)
        if held == planned:
            return []
        return [BlockDifference(kind=BlockDifferenceKind.ROOMS, pms_rooms=held, plan_rooms=planned)]
    names = [
        *dict.fromkeys(line.category for line in plan),
        *dict.fromkeys(
            types.name(item.room_type)
            for item in block.room_types
            if not any(types.same(line.category, item.room_type) for line in plan)
        ),
    ]
    found = []
    for name in names:
        planned = max(cells.get(name, 0) for cells in nights)
        held = sum(item.rooms for item in block.room_types if types.same(name, item.room_type))
        if held != planned:
            found.append(
                BlockDifference(
                    kind=BlockDifferenceKind.ROOMS,
                    room_type=name,
                    pms_rooms=held,
                    plan_rooms=planned,
                )
            )
    return found


def _rooms(block: PmsBlock) -> int:
    return sum(item.rooms for item in block.room_types)


def _candidates(
    blocks: Sequence[PmsBlock],
    plan: Sequence[PlanLine],
    row: SalesInquiry,
    rules: SalesConfig,
    taken: Sequence[str],
) -> list[PmsBlock]:
    stay = _stay(row, plan)
    if stay is None:
        return []
    planned = max((sum(cells.values()) for cells in rooms_by_night(plan).values()), default=0)
    same = [
        block
        for block in blocks
        if (block.arrival, block.departure) == stay
        and (not rules.pms_hold_statuses or is_hold(block, rules))
        and not any(same_code(block.block_code, code) for code in taken)
    ]
    return sorted(same, key=lambda b: (abs(_rooms(b) - planned), b.block_code))[:MAX_CANDIDATES]


async def _codes_elsewhere(session: AsyncSession, inquiry_id: uuid.UUID) -> list[str]:
    """Коды блоков, отмеченные у других запросов: отказ и передача свой блок отпускают."""
    values = await session.scalars(
        select(SalesMilestone.value)
        .join(SalesInquiry, SalesInquiry.id == SalesMilestone.inquiry_id)
        .where(
            SalesMilestone.key == MilestoneKey.OPERA_BLOCK.value,
            SalesMilestone.inquiry_id != inquiry_id,
            SalesInquiry.status.not_in([InquiryStatus.LOST, InquiryStatus.TRANSFERRED]),
        )
    )
    return [value for value in values if value is not None]


def _read(block: PmsBlock, types: RoomTypes) -> BlockRead:
    return BlockRead(
        code=block.block_code,
        status=block.status,
        arrival=block.arrival,
        departure=block.departure,
        cutoff=block.cutoff,
        rooms=_rooms(block),
        picked_up=sum(item.picked_up for item in block.room_types),
        room_types=[
            BlockTypeRow(
                room_type=types.name(item.room_type),
                rooms=item.rooms,
                picked_up=item.picked_up,
                arrived=item.arrived,
                cancelled=item.cancelled,
            )
            for item in block.room_types
        ],
    )
