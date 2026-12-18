"""Группа (spec 0098 §5–§6): сроки, раздел «Группа» карточки, наличие «ночь × категория».

Срок группы — поставленный рукой, иначе по правилу отеля: `*_days` до заезда
(`TenantConfig.sales`); правила нет — срок не задан, его ставит менеджер. Срок рукой в прошлом —
ERR-SALES-007; пусто — снова по правилу. Задачи по срокам ставит `task_group_rules.py` по
`group_deadlines_due`. Наличие по категориям PMS ещё не отдаёт — клетка «нет данных»; число
по всему отелю — из отчёта свободных номеров (spec 0059), подпись «не подтверждение».
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    acting,
    hotel_today,
    load_config,
    load_inquiry,
    lock_row,
    require_open,
    sales_config,
)
from hospitality.modules.sales.availability import live_room_lines
from hospitality.modules.sales.group_models import SalesGroup
from hospitality.modules.sales.group_schemas import (
    DeadlineKey,
    GroupDeadline,
    GroupDeadlineDue,
    GroupDeadlinesWrite,
    GroupRead,
    NightCell,
    NightRow,
    NightTable,
)
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.rooming import (
    diff_versions,
    latest_version,
    require_group,
    version_numbers,
    version_read,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.sheets import build_draft
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.pms import pms_or_none
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_COLUMNS: dict[DeadlineKey, str] = {
    DeadlineKey.HOLD: "hold_until",
    DeadlineKey.PREPAYMENT: "prepayment_due",
    DeadlineKey.FINAL_LIST: "final_list_due",
    DeadlineKey.FREE_REDUCTION: "free_reduction_until",
}


def _rule_days(rules: SalesConfig, key: DeadlineKey) -> int | None:
    return {
        DeadlineKey.HOLD: rules.hold_days,
        DeadlineKey.PREPAYMENT: rules.prepayment_days,
        DeadlineKey.FINAL_LIST: rules.final_list_days,
        DeadlineKey.FREE_REDUCTION: rules.free_reduction_days,
    }[key]


def deadlines(
    row: SalesInquiry, group: SalesGroup | None, rules: SalesConfig
) -> list[GroupDeadline]:
    result = []
    for key, column in _COLUMNS.items():
        manual = getattr(group, column) if group is not None else None
        days = _rule_days(rules, key)
        by_rule = row.check_in - timedelta(days=days) if row.check_in and days is not None else None
        result.append(GroupDeadline(key=key, due=manual or by_rule, manual=manual is not None))
    return result


async def _group(session: AsyncSession, inquiry_id: uuid.UUID) -> SalesGroup | None:
    return await session.scalar(select(SalesGroup).where(SalesGroup.inquiry_id == inquiry_id))


async def _read(session: AsyncSession, row: SalesInquiry, rules: SalesConfig) -> GroupRead:
    latest = await latest_version(session, row.id)
    return GroupRead(
        inquiry_id=row.id,
        deadlines=deadlines(row, await _group(session, row.id), rules),
        rooming=await version_read(session, latest) if latest is not None else None,
        rooming_versions=await version_numbers(session, row.id),
        diff=await diff_versions(session, row.id, latest.version) if latest is not None else None,
        sheet=await build_draft(session, row, rules.group_sheet_services),
    )


async def get_group(actor: SalesActor, inquiry_id: uuid.UUID) -> GroupRead:
    """Раздел «Группа» карточки; не группа — 002."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        require_group(row)
        return await _read(session, row, config.sales)


async def set_group_deadlines(
    actor: SalesActor, inquiry_id: uuid.UUID, data: GroupDeadlinesWrite
) -> GroupRead:
    """Сроки рукой открытой группы; пусто — по правилу отеля."""
    config = await sales_config(actor)
    today = hotel_today(config)
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_group(row)
        require_open(row)
        group = await _group(session, row.id)
        values = {_COLUMNS[key]: getattr(data, key.value) for key in DeadlineKey}
        for column, value in values.items():
            unchanged = group is not None and getattr(group, column) == value
            if value is not None and value < today and not unchanged:
                raise AppError(
                    code=ERR_SALES_DUE_DATE_PAST, message="Deadline is in the past", status_code=422
                )
        if group is None:
            group = SalesGroup(inquiry_id=row.id, updated_by_user_id=actor.user_id)
            session.add(group)
        for column, value in values.items():
            setattr(group, column, value)
        group.updated_by_user_id = actor.user_id
        await session.flush()
        read = await _read(session, row, config.sales)
    logger.info(
        "sales.group_deadlines_set",
        inquiry_id=str(inquiry_id),
        manual=sum(item.manual for item in read.deadlines),
        **acting(actor, row.department),
    )
    return read


async def group_deadlines_due(until: date) -> list[GroupDeadlineDue]:
    """Сроки открытых групп не позже `until` — для задач по срокам и обзора. Под
    `tenant_context` вызывающего; флаг раздела не важен — его проверяет вызывающий."""
    rules = (await load_config(check_flag=False)).sales
    result: list[GroupDeadlineDue] = []
    async with session_scope() as session:
        rows = await session.execute(
            select(SalesInquiry, SalesGroup)
            .outerjoin(SalesGroup, SalesGroup.inquiry_id == SalesInquiry.id)
            .where(
                SalesInquiry.kind == InquiryKind.GROUP,
                SalesInquiry.status.not_in(FINAL_STATUSES),
            )
            .order_by(SalesInquiry.number)
        )
        for row, group in rows.all():
            for item in deadlines(row, group, rules):
                if item.due is not None and item.due <= until:
                    result.append(
                        GroupDeadlineDue(
                            inquiry_id=row.id,
                            number=row.number,
                            department=row.department,
                            manager_user_id=row.manager_user_id,
                            key=item.key,
                            due=item.due,
                        )
                    )
    return result


async def night_table(actor: SalesActor, inquiry_id: uuid.UUID) -> NightTable:
    """Наличие «ночь × категория» по строкам номеров «живой» версии; без строк — шапка
    одной категорией «Номер»."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        lines = [
            (line.room_type or "Номер", line.rooms or 0, line.check_in, line.check_out)
            for line in await live_room_lines(session, row.id)
            if line.check_in is not None and line.check_out is not None
        ]
    if not lines and row.check_in and row.check_out and row.rooms_count:
        lines = [("Номер", row.rooms_count, row.check_in, row.check_out)]
    categories = list(dict.fromkeys(name.strip() for name, _, _, _ in lines))
    nights: dict[date, dict[str, int]] = {}
    for name, rooms, check_in, check_out in lines:
        day = check_in
        while day < check_out:
            cell = nights.setdefault(day, {})
            cell[name.strip()] = cell.get(name.strip(), 0) + rooms
            day += timedelta(days=1)
    rows = [
        NightRow(
            night=night,
            cells=[
                NightCell(room_type=name, needed=nights[night].get(name, 0)) for name in categories
            ],
            needed=sum(nights[night].values()),
        )
        for night in sorted(nights)
    ]
    free_min, taken_at = await _hotel_free(sorted(nights))
    return NightTable(
        categories=categories, rows=rows, hotel_free_min=free_min, hotel_taken_at=taken_at
    )


async def _hotel_free(nights: list[date]) -> tuple[int | None, datetime | None]:
    pms = pms_or_none()
    if pms is None or not nights:
        return None, None
    availability = await pms.fetch_availability(current_tenant_id())
    if availability is None:
        return None, None
    known = {item.night: item.free_rooms for item in availability.nights}
    if not all(night in known for night in nights):
        return None, availability.taken_at
    return min(known[night] for night in nights), availability.taken_at
