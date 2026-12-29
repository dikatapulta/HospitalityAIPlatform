"""Страница «Листы для служб» и «Принято» (spec 0098 §6): сотрудник службы-получателя.

Службы видят лист без отметки раздела: страницу открывает служба сотрудника среди получателей
последней версии; менеджер отеля видит все. Гостей поимённо видит ресепшен, остальные — числа.
«Принято» ставится на последнюю версию: прежняя — 002 («лист изменился»). Листы без «Принято»
за `sheet_ack_hours` до заезда отдаёт `sheets_awaiting_ack` — задаче менеджеру
(`task_group_rules.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import date, datetime, time, timedelta

from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.sales.access import invalid_transition, load_config, not_found
from hospitality.modules.sales.group_models import SalesSheet, SalesSheetAck
from hospitality.modules.sales.group_schemas import (
    RoomingRowRead,
    ServiceSheet,
    SheetAwaitingAck,
    SheetRead,
)
from hospitality.modules.sales.models import InquiryKind, InquiryStatus, SalesInquiry
from hospitality.modules.sales.rooming import version_rows
from hospitality.modules.sales.sheets import latest_sheet, sheet_read
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_services import has_reception
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


def _latest_per_inquiry() -> Select[SalesSheet, int]:
    newest = (
        select(SalesSheet.inquiry_id, func.max(SalesSheet.version).label("version"))
        .group_by(SalesSheet.inquiry_id)
        .subquery()
    )
    return (
        select(SalesSheet, SalesInquiry.number)
        .join(
            newest,
            (newest.c.inquiry_id == SalesSheet.inquiry_id)
            & (newest.c.version == SalesSheet.version),
        )
        .join(SalesInquiry, SalesInquiry.id == SalesSheet.inquiry_id)
        .where(
            SalesInquiry.kind == InquiryKind.GROUP,
            SalesInquiry.status.not_in(FINAL_STATUSES - {InquiryStatus.CLOSED}),
        )
    )


async def service_sheets(
    service_keys: Collection[str], *, sees_all: bool, today: date
) -> list[ServiceSheet]:
    """«Листы для служб»: последние версии листов ближайших заездов (с вчерашнего дня), где
    служба сотрудника среди получателей; менеджер отеля (`sees_all`) видит все. Раздел
    выключен — 001."""
    await load_config()
    keys = set(service_keys)
    result: list[ServiceSheet] = []
    async with session_scope() as session:
        rows = await session.execute(
            _latest_per_inquiry()
            .where(SalesSheet.departure_date >= today - timedelta(days=1))
            .order_by(SalesSheet.arrival_date, SalesInquiry.number)
        )
        for sheet, number in rows.all():
            mine = [key for key in sheet.services if key in keys]
            if not mine and not sees_all:
                continue
            guests = None
            if has_reception(keys) or sees_all:
                guests = (
                    [
                        RoomingRowRead.model_validate(item)
                        for item in await version_rows(session, sheet.rooming_version_id)
                    ]
                    if sheet.rooming_version_id is not None
                    else []
                )
            result.append(
                ServiceSheet(
                    sheet=await sheet_read(session, sheet, number),
                    my_services=mine,
                    guests_list=guests,
                )
            )
    return result


async def ack_sheet(
    user_id: uuid.UUID, service_keys: Collection[str], sheet_id: uuid.UUID
) -> SheetRead:
    """«Принято» за службы сотрудника среди получателей версии. Чужой лист — 001, прежняя
    версия — 002, повтор — без изменений (P-8)."""
    await load_config()
    async with session_scope() as session:
        sheet = await session.get(SalesSheet, sheet_id)
        mine = [key for key in (sheet.services if sheet else []) if key in set(service_keys)]
        if sheet is None or not mine:
            raise not_found("Sheet")
        newest = await latest_sheet(session, sheet.inquiry_id)
        if newest is None or newest.id != sheet.id:
            raise invalid_transition("The sheet has a newer version")
        for key in mine:
            await session.execute(
                insert(SalesSheetAck)
                .values(
                    id=uuid.uuid4(),
                    tenant_id=sheet.tenant_id,
                    sheet_id=sheet.id,
                    service_key=key,
                    user_id=user_id,
                    acked_at=utc_now(),
                )
                .on_conflict_do_nothing(constraint="uq_sales_sheet_acks_service")
            )
        number = await session.scalar(
            select(SalesInquiry.number).where(SalesInquiry.id == sheet.inquiry_id)
        )
        read = await sheet_read(session, sheet, number or 0)
    logger.info(
        "sales.sheet_acked", sheet_id=str(sheet_id), services=len(mine), user_id=str(user_id)
    )
    return read


def arrival_moment(sheet: SalesSheet | SheetRead, config: TenantConfig) -> datetime:
    """Заезд по поясу отеля: время листа или начало дня."""
    hour = time.fromisoformat(sheet.arrival_time) if sheet.arrival_time else time(0, 0)
    return datetime.combine(sheet.arrival_date, hour, tzinfo=config.tzinfo)


async def sheets_awaiting_ack(now: datetime) -> list[SheetAwaitingAck]:
    """Последние листы открытых групп без «Принято» какой-то службы, когда до заезда осталось
    меньше `sheet_ack_hours` (для задачи менеджеру). Под `tenant_context` вызывающего."""
    config = await load_config(check_flag=False)
    window = timedelta(hours=config.sales.sheet_ack_hours)
    result: list[SheetAwaitingAck] = []
    async with session_scope() as session:
        rows = await session.execute(
            _latest_per_inquiry().where(
                SalesInquiry.status.not_in(FINAL_STATUSES),
                SalesSheet.arrival_date >= (now - timedelta(days=1)).date(),
            )
        )
        for sheet, number in rows.all():
            arrival = arrival_moment(sheet, config)
            if not arrival - window <= now < arrival:
                continue
            read = await sheet_read(session, sheet, number)
            if not read.pending_services:
                continue
            inquiry = await session.get(SalesInquiry, sheet.inquiry_id)
            if inquiry is None:
                continue
            result.append(
                SheetAwaitingAck(
                    inquiry_id=sheet.inquiry_id,
                    number=number,
                    department=inquiry.department,
                    manager_user_id=inquiry.manager_user_id,
                    sheet_id=sheet.id,
                    version=sheet.version,
                    arrival_date=sheet.arrival_date,
                    arrival_at=arrival,
                    pending_services=read.pending_services,
                )
            )
    return result
