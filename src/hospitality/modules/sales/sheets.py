"""Лист для служб — «Лист заезда группы» (spec 0098 §6): версии, «Принято», страница службы.

«Отправить службам» публикует версию: даты, гостей и номера по типам — из запроса, расчёта и
последней версии списка гостей; время заезда, ранний заезд, поздний выезд, питание и пожелания
пишет менеджер. Получатели — `TenantConfig.sales.group_sheet_services` (пусто — 008). Тот же
лист, что последняя версия, второй версии не даёт (P-8); другой — новая версия со строками
«что изменилось» и новым кругом «Принято». Отправка ставит шаг «Передано службам». Пуш
сотрудникам служб шлёт кабинет.

Службы видят лист без отметки раздела: страницу «Листы для служб» открывает служба сотрудника
среди получателей. Гостей поимённо видит ресепшен, остальные — числа. «Принято» ставится на
последнюю версию: прежняя — 002 («лист изменился»).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    load_inquiry,
    lock_row,
    require_edit,
    require_open,
    sales_config,
    setting_missing,
)
from hospitality.modules.sales.availability import live_room_lines
from hospitality.modules.sales.events import SalesMilestoneMarked
from hospitality.modules.sales.group_models import SalesRoomingVersion, SalesSheet, SalesSheetAck
from hospitality.modules.sales.group_schemas import (
    SheetAckRead,
    SheetDraft,
    SheetInput,
    SheetRead,
    SheetRooms,
)
from hospitality.modules.sales.models import (
    SalesInquiry,
    SalesMilestone,
)
from hospitality.modules.sales.quote_models import SalesQuoteLine
from hospitality.modules.sales.rooming import (
    latest_version,
    require_group,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import MilestoneKey
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_TEXTS: tuple[tuple[str, str], ...] = (
    ("early_check_in", "Ранний заезд"),
    ("late_check_out", "Поздний выезд"),
    ("meals", "Питание"),
    ("wishes", "Пожелания"),
)


def _rooms_by_type(row: SalesInquiry, lines: Sequence[SalesQuoteLine]) -> list[SheetRooms]:
    """Номера по типам: наибольшее за ночь по строкам «живой» версии; без строк — шапка."""
    nightly: dict[str, dict[int, int]] = {}
    for line in lines:
        if line.check_in is None or line.check_out is None:
            continue
        nights = nightly.setdefault((line.room_type or "Номер").strip(), {})
        for night in range(line.check_in.toordinal(), line.check_out.toordinal()):
            nights[night] = nights.get(night, 0) + (line.rooms or 0)
    if nightly:
        return [
            SheetRooms(room_type=room_type, rooms=max(nights.values(), default=0))
            for room_type, nights in nightly.items()
        ]
    return [SheetRooms(room_type="Номер", rooms=row.rooms_count)] if row.rooms_count else []


async def build_draft(
    session: AsyncSession, row: SalesInquiry, rules_services: Sequence[str]
) -> SheetDraft:
    rooming = await latest_version(session, row.id)
    last = await latest_sheet(session, row.id)
    return SheetDraft(
        arrival_date=row.check_in,
        departure_date=row.check_out,
        guests=rooming.rows_count if rooming is not None else row.guests_count,
        rooms=_rooms_by_type(row, await live_room_lines(session, row.id)),
        manager_user_id=row.manager_user_id,
        services=list(rules_services),
        rooming_version=rooming.version if rooming is not None else None,
        last=await sheet_read(session, last, row.number) if last is not None else None,
    )


async def latest_sheet(session: AsyncSession, inquiry_id: uuid.UUID) -> SalesSheet | None:
    return await session.scalar(
        select(SalesSheet)
        .where(SalesSheet.inquiry_id == inquiry_id)
        .order_by(SalesSheet.version.desc())
        .limit(1)
    )


async def sheet_read(session: AsyncSession, sheet: SalesSheet, number: int) -> SheetRead:
    acks = await session.scalars(
        select(SalesSheetAck)
        .where(SalesSheetAck.sheet_id == sheet.id)
        .order_by(SalesSheetAck.acked_at)
    )
    return SheetRead(
        id=sheet.id,
        inquiry_id=sheet.inquiry_id,
        number=number,
        version=sheet.version,
        arrival_date=sheet.arrival_date,
        arrival_time=sheet.arrival_time,
        departure_date=sheet.departure_date,
        guests=sheet.guests,
        rooms=[SheetRooms.model_validate(item) for item in sheet.rooms],
        early_check_in=sheet.early_check_in,
        late_check_out=sheet.late_check_out,
        meals=sheet.meals,
        wishes=sheet.wishes,
        manager_user_id=sheet.manager_user_id,
        services=list(sheet.services),
        rooming_version_id=sheet.rooming_version_id,
        changes=list(sheet.changes),
        sent_at=sheet.sent_at,
        sent_by_user_id=sheet.sent_by_user_id,
        acks=[SheetAckRead.model_validate(ack) for ack in acks],
    )


def _short(value: date) -> str:
    return value.strftime("%d.%m")


def changes(
    before: SalesSheet, after: SalesSheet, versions: tuple[int | None, int | None]
) -> list[str]:
    """Строки «что изменилось» новой версии против прежней — для служб, без имён и денег."""
    lines: list[str] = []
    if before.arrival_date != after.arrival_date:
        lines.append(f"Заезд {_short(before.arrival_date)} → {_short(after.arrival_date)}")
    if before.departure_date != after.departure_date:
        lines.append(f"Выезд {_short(before.departure_date)} → {_short(after.departure_date)}")
    if before.arrival_time != after.arrival_time:
        lines.append(f"Время заезда {before.arrival_time or '—'} → {after.arrival_time or '—'}")
    if before.guests != after.guests:
        lines.append(f"Гостей {before.guests} → {after.guests}")
    old_rooms = {item["room_type"]: item["rooms"] for item in before.rooms}
    new_rooms = {item["room_type"]: item["rooms"] for item in after.rooms}
    for room_type in dict.fromkeys([*old_rooms, *new_rooms]):
        was, now = old_rooms.get(room_type, 0), new_rooms.get(room_type, 0)
        if was != now:
            lines.append(f"{room_type}: номеров {was} → {now}")
    for name, label in _TEXTS:
        if getattr(before, name) != getattr(after, name):
            lines.append(f"{label}: изменено")
    if versions[0] != versions[1] and versions[1] is not None:
        lines.append(f"Список гостей: версия {versions[1]}")
    if before.manager_user_id != after.manager_user_id:
        lines.append("Сменился менеджер группы")
    return lines


def _same(before: SalesSheet, after: SalesSheet) -> bool:
    fields = (
        "arrival_date",
        "arrival_time",
        "departure_date",
        "guests",
        "rooms",
        "early_check_in",
        "late_check_out",
        "meals",
        "wishes",
        "manager_user_id",
        "rooming_version_id",
    )
    same_fields = all(getattr(before, name) == getattr(after, name) for name in fields)
    return same_fields and sorted(before.services) == sorted(after.services)


def _needs(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


async def send_sheet(actor: SalesActor, inquiry_id: uuid.UUID, data: SheetInput) -> SheetRead:
    """«Отправить службам»: новая версия листа или та же, если ничего не изменилось."""
    config = await sales_config(actor)
    services = list(config.sales.group_sheet_services)
    if not services:
        raise setting_missing("Group sheet services are not set")
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_group(row)
        require_open(row)
        draft = await build_draft(session, row, services)
        if draft.arrival_date is None or draft.departure_date is None:
            raise _needs("Set the group dates first")
        if not draft.guests:
            raise _needs("Set the number of guests or upload the guest list")
        rooming = await latest_version(session, row.id)
        last = await latest_sheet(session, row.id)
        sheet = SalesSheet(
            inquiry_id=row.id,
            version=(last.version + 1) if last is not None else 1,
            arrival_date=draft.arrival_date,
            arrival_time=data.arrival_time,
            departure_date=draft.departure_date,
            guests=draft.guests,
            rooms=[item.model_dump() for item in draft.rooms],
            early_check_in=data.early_check_in,
            late_check_out=data.late_check_out,
            meals=data.meals,
            wishes=data.wishes,
            manager_user_id=row.manager_user_id,
            services=services,
            rooming_version_id=rooming.id if rooming is not None else None,
            sent_by_user_id=actor.user_id,
            on_behalf_of_user_id=require_edit(actor, row.department),
        )
        if last is not None and _same(last, sheet):
            same = await sheet_read(session, last, row.number)
            return same.model_copy(update={"created": False})
        if last is not None:
            previous_rooming = draft.last.rooming_version_id if draft.last else None
            sheet.changes = changes(
                last,
                sheet,
                (
                    await _rooming_number(session, previous_rooming),
                    rooming.version if rooming is not None else None,
                ),
            )
        session.add(sheet)
        await _mark_notified(session, actor, row)
        await session.flush()
        read = await sheet_read(session, sheet, row.number)
    logger.info(
        "sales.sheet_sent",
        inquiry_id=str(inquiry_id),
        sheet_id=str(read.id),
        version=read.version,
        services=len(read.services),
        **acting(actor, row.department),
    )
    return read


async def _rooming_number(session: AsyncSession, version_id: uuid.UUID | None) -> int | None:
    if version_id is None:
        return None
    return await session.scalar(
        select(SalesRoomingVersion.version).where(SalesRoomingVersion.id == version_id)
    )


async def _mark_notified(session: AsyncSession, actor: SalesActor, row: SalesInquiry) -> None:
    """Шаг «Передано службам» — отправкой листа, если его ещё не отметили."""
    key = MilestoneKey.SERVICES_NOTIFIED.value
    added = await session.scalar(
        insert(SalesMilestone)
        .values(
            id=uuid.uuid4(),
            tenant_id=row.tenant_id,
            inquiry_id=row.id,
            key=key,
            marked_at=utc_now(),
            marked_by_user_id=actor.user_id,
        )
        .on_conflict_do_nothing(constraint="uq_sales_milestones_key")
        .returning(SalesMilestone.id)
    )
    if added is not None:
        await publish(session, SalesMilestoneMarked(inquiry_id=row.id, key=key))


async def list_sheets(actor: SalesActor, inquiry_id: uuid.UUID) -> list[SheetRead]:
    """Версии листа запроса, последняя первой."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        sheets = await session.scalars(
            select(SalesSheet)
            .where(SalesSheet.inquiry_id == row.id)
            .order_by(SalesSheet.version.desc())
        )
        return [await sheet_read(session, sheet, row.number) for sheet in sheets]
