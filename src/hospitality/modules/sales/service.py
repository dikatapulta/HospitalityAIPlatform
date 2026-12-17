"""Запрос отдела продаж: запись, карточка, список (spec 0098 §3, §4).

Номер «П-{n}» — сквозной в отеле: `max + 1`, гонку двух создателей ловит уникальный индекс, и
номер пересчитывается (канон дневного номера заявки `requests.service`). Вид запроса отдела
номеров выводит порог группы: от `group_min_rooms` — группа и менеджер по группам, ниже —
бронь с подсказкой «Передать в отдел бронирования» (`grouping.py`). Роли сделки — заказчик,
плательщик, получатель услуг, контактное лицо: плательщик или получатель, совпавший с заказчиком,
хранится как NULL — «тот же, кто заказчик», и следует за ним при смене заказчика.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    load_inquiry,
    require_edit,
    role_client_unknown,
    sales_config,
)
from hospitality.modules.sales.client_models import SalesClient, SalesContact
from hospitality.modules.sales.events import SalesInquiryCreated
from hospitality.modules.sales.models import (
    InquiryKind,
    InquiryStatus,
    SalesAvailabilityCheck,
    SalesInquiry,
    SalesMilestone,
)
from hospitality.modules.sales.schemas import (
    AvailabilityCheckRead,
    InquiryCreate,
    InquiryRead,
    MilestoneRead,
    SalesActor,
)
from hospitality.modules.sales.steps import TRANSFERABLE_STATUSES, MilestoneKey, next_step
from hospitality.platform.sales_access import SalesDepartment
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.staff_sales_access import load_member_sales_access
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_inquiry
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_NUMBER_CONSTRAINT: Final = "uq_sales_inquiries_number"
_MAX_NUMBER_ATTEMPTS: Final = 5
_LIST_LIMIT: Final = 500


def derive_kind(
    department: SalesDepartment,
    kind: InquiryKind | None,
    rooms_count: int | None,
    rules: SalesConfig,
) -> InquiryKind:
    """Вид по отделу и порогу группы (§4); условия на период порогом не меряются."""
    if department is SalesDepartment.EVENTS:
        return kind or InquiryKind.EVENT
    if kind is InquiryKind.AGREEMENT:
        return kind
    if rooms_count is not None:
        return InquiryKind.GROUP if rooms_count >= rules.group_min_rooms else InquiryKind.BOOKING
    return kind or InquiryKind.BOOKING


def transfer_suggested(row: SalesInquiry) -> bool:
    """Подсказка «Брони до {n} номеров ведёт отдел бронирования» (§4)."""
    return (
        row.department is SalesDepartment.ROOMS
        and row.kind is InquiryKind.BOOKING
        and row.status in TRANSFERABLE_STATUSES
        and not row.kept_in_sales
    )


async def check_manager(user_id: uuid.UUID, department: SalesDepartment) -> None:
    """Менеджер запроса — сотрудник, ведущий этот отдел по своей отметке; иначе 422."""
    access = await load_member_sales_access(user_id, current_tenant_id())
    if access is None or not access.can_edit(department):
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Manager must be a member of the sales department",
            status_code=422,
        )


async def _group_manager(rules: SalesConfig, department: SalesDepartment) -> uuid.UUID | None:
    """Первый из менеджеров по группам, у кого ещё есть отметка отдела; ушёл — следующий."""
    for user_id in rules.group_manager_ids:
        access = await load_member_sales_access(user_id, current_tenant_id())
        if access is not None and access.can_edit(department):
            return user_id
        logger.warning("sales.group_manager_unavailable", manager_user_id=str(user_id))
    return None


async def check_roles(
    session: AsyncSession,
    *,
    client_id: uuid.UUID | None,
    contact_id: uuid.UUID | None,
    payer_client_id: uuid.UUID | None = None,
    recipient_client_id: uuid.UUID | None = None,
) -> None:
    """Роли сделки (§3) — клиенты этого отеля (RLS), контактное лицо — заказчика; иначе 011."""
    for role, role_client_id in (
        ("Customer", client_id),
        ("Payer", payer_client_id),
        ("Service recipient", recipient_client_id),
    ):
        if role_client_id is not None and await session.get(SalesClient, role_client_id) is None:
            raise role_client_unknown(role)
    if contact_id is not None:
        contact = await session.get(SalesContact, contact_id)
        if contact is None or contact.client_id != client_id:
            raise role_client_unknown("Contact person")


def own_role(role_client_id: uuid.UUID | None, client_id: uuid.UUID | None) -> uuid.UUID | None:
    """Плательщик или получатель, совпавший с заказчиком, — «тот же, кто заказчик» (NULL)."""
    return None if role_client_id == client_id else role_client_id


async def create_inquiry(actor: SalesActor, data: InquiryCreate) -> InquiryRead:
    """Записать запрос: номер, вид по порогу, менеджер, событие `sales_inquiry.created`.
    Связанный запрос другого отдела создаёт тот, кто правит исходный."""
    config = await sales_config(actor)
    # Запрос другому отделу создают из своей карточки (spec 0099 §4): право — на связанный.
    if data.linked_inquiry_id is None:
        require_edit(actor, data.department)
    kind = derive_kind(data.department, data.kind, data.rooms_count, config.sales)
    manager_id = data.manager_user_id
    if manager_id is not None:
        await check_manager(manager_id, data.department)
    elif kind is InquiryKind.GROUP:
        manager_id = await _group_manager(config.sales, data.department)
    for attempt in range(_MAX_NUMBER_ATTEMPTS):
        try:
            async with session_scope() as session:
                row = await _insert(session, actor, data, kind=kind, manager_id=manager_id)
                read = await build_read(session, actor, row)
        except IntegrityError as error:
            if _NUMBER_CONSTRAINT not in str(error) or attempt == _MAX_NUMBER_ATTEMPTS - 1:
                raise
            logger.info("sales.inquiry_number_collision_retry", attempt=attempt + 1)
            continue
        record_sales_inquiry(read.department.value, read.source.value)
        logger.info(
            "sales.inquiry_created",
            inquiry_id=str(read.id),
            number=read.number,
            department=read.department.value,
            kind=read.kind.value,
            source=read.source.value,
            **acting(actor, read.department),
        )
        return read
    raise AssertionError("unreachable: цикл выше либо возвращает, либо пробрасывает")


async def _insert(
    session: AsyncSession,
    actor: SalesActor,
    data: InquiryCreate,
    *,
    kind: InquiryKind,
    manager_id: uuid.UUID | None,
) -> SalesInquiry:
    await check_roles(
        session,
        client_id=data.client_id,
        contact_id=data.contact_id,
        payer_client_id=data.payer_client_id,
        recipient_client_id=data.recipient_client_id,
    )
    linked: SalesInquiry | None = None
    if data.linked_inquiry_id is not None:
        linked = await load_inquiry(session, actor, data.linked_inquiry_id, edit=True)
        if linked.department is data.department:
            raise AppError(
                code=VALIDATION_ERROR_CODE,
                message="A linked inquiry belongs to the other department",
                status_code=422,
            )
    number = (await session.scalar(select(func.max(SalesInquiry.number)))) or 0
    row = SalesInquiry(
        id=uuid.uuid4(),
        number=number + 1,
        department=data.department,
        kind=kind,
        source=data.source,
        status=InquiryStatus.NEW,
        client_id=data.client_id,
        contact_id=data.contact_id,
        payer_client_id=own_role(data.payer_client_id, data.client_id),
        recipient_client_id=own_role(data.recipient_client_id, data.client_id),
        showroom_request_id=data.showroom_request_id,
        summary=data.summary,
        check_in=data.check_in,
        check_out=data.check_out,
        rooms_count=data.rooms_count,
        guests_count=data.guests_count,
        manager_user_id=manager_id,
        received_at=data.received_at or utc_now(),
        linked_inquiry_id=linked.id if linked is not None else None,
        not_same_group_ids=[],
        created_by_user_id=actor.user_id,
    )
    session.add(row)
    await session.flush()
    # Связь видна с обеих сторон: в карточке залов — запрос номеров, и наоборот (spec 0099 §4).
    if linked is not None and linked.linked_inquiry_id is None:
        linked.linked_inquiry_id = row.id
    await publish(
        session,
        SalesInquiryCreated(
            inquiry_id=row.id,
            number=row.number,
            department=row.department,
            kind=row.kind,
            source=row.source,
        ),
    )
    return row


async def build_read(session: AsyncSession, actor: SalesActor, row: SalesInquiry) -> InquiryRead:
    return (await list_reads(session, actor, [row]))[0]


async def _milestones(
    session: AsyncSession, inquiry_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[MilestoneRead]]:
    rows = await session.scalars(
        select(SalesMilestone)
        .where(SalesMilestone.inquiry_id.in_(inquiry_ids))
        .order_by(SalesMilestone.marked_at)
    )
    by_inquiry: dict[uuid.UUID, list[MilestoneRead]] = defaultdict(list)
    for mark in rows:
        if mark.key in MilestoneKey:  # ключ, записанный образом новее, пропускается
            by_inquiry[mark.inquiry_id].append(MilestoneRead.model_validate(mark))
    return by_inquiry


async def _availability_checks(
    session: AsyncSession, inquiry_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, SalesAvailabilityCheck]:
    rows = await session.scalars(
        select(SalesAvailabilityCheck).where(SalesAvailabilityCheck.inquiry_id.in_(inquiry_ids))
    )
    return {row.inquiry_id: row for row in rows}


def _to_read(
    actor: SalesActor,
    row: SalesInquiry,
    marks: Sequence[MilestoneRead],
    check: SalesAvailabilityCheck | None,
) -> InquiryRead:
    read = InquiryRead.model_validate(row)
    valid = check is not None and check.cleared_at is None
    return read.model_copy(
        update={
            "milestones": list(marks),
            "next_step": next_step(row.kind, {mark.key for mark in marks}),
            "transfer_suggested": transfer_suggested(row),
            "editable": actor.can_edit(row.department),
            "availability_check": AvailabilityCheckRead.model_validate(check) if valid else None,
            "availability_stale": check is not None and not valid,
        }
    )


async def get_inquiry(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryRead:
    """Карточка запроса видимого отдела; иначе 001 (связанный чужой — `get_link_card`)."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        return await build_read(session, actor, row)


async def list_inquiries(
    actor: SalesActor,
    *,
    department: SalesDepartment | None = None,
    statuses: Collection[InquiryStatus] | None = None,
) -> list[InquiryRead]:
    """Запросы видимых отделов, новые сверху. Связанный запрос чужого отдела сюда не попадает —
    его открывают из карточки."""
    await sales_config(actor)
    departments = actor.visible_departments
    if department is not None:
        departments = departments & {department}
    if not departments:
        return []
    query = select(SalesInquiry).where(SalesInquiry.department.in_(departments))
    if statuses:
        query = query.where(SalesInquiry.status.in_(statuses))
    query = query.order_by(SalesInquiry.received_at.desc()).limit(_LIST_LIMIT)
    async with session_scope() as session:
        return await list_reads(session, actor, list(await session.scalars(query)))


async def list_reads(
    session: AsyncSession, actor: SalesActor, rows: Sequence[SalesInquiry]
) -> list[InquiryRead]:
    ids = [row.id for row in rows]
    marks = await _milestones(session, ids)
    checks = await _availability_checks(session, ids)
    return [_to_read(actor, row, marks.get(row.id, []), checks.get(row.id)) for row in rows]
