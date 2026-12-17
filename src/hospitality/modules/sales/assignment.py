"""Ответственный запроса (spec 0098 §4, spec 0108 §3–§4): «Без ответственного», «Взять себе»,
«Назначить», «Передать…».

У запроса всегда видно, чей он: без менеджера он в общей очереди отдела «Без ответственного»,
с возрастом от получения (задача руководителю по норме первого ответа — #1514). «Взять себе»
невзятый — любой, кто ведёт отдел; назначить и передать чужой — полномочие `assign`
(руководитель); своё передаёт или снимает сам менеджер — и его заместитель «за» него. Каждая
смена — строка `sales_handovers` для ленты «Передан: {от кого} → {кому}» с «Что важно знать
преемнику» шифртекстом. Повтор того же менеджера — без изменений (P-8).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    forbidden,
    invalid_transition,
    load_inquiry,
    lock_row,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.models import SalesHandover, SalesInquiry
from hospitality.modules.sales.schemas import InquiryRead, SalesActor
from hospitality.modules.sales.service import build_read, check_manager, list_reads
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.modules.sales.work_schemas import (
    MAX_HANDOVER_NOTE,
    HandoverRead,
    UnassignedRead,
)
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_HANDOVERS: Final = "sales_handovers"
_NOTE: Final = "note_ciphertext"
_QUEUE_LIMIT: Final = 500


def _note_aad(handover_id: uuid.UUID) -> str:
    return field_aad(current_tenant_id(), _HANDOVERS, handover_id, _NOTE)


def clean_note(note: str | None) -> str | None:
    note = (note or "").strip()
    if len(note) > MAX_HANDOVER_NOTE:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message=f"Note is at most {MAX_HANDOVER_NOTE} characters",
            status_code=422,
        )
    return note or None


def write_handover(
    session: AsyncSession,
    row: SalesInquiry,
    to_user_id: uuid.UUID | None,
    *,
    by_user_id: uuid.UUID | None,
    on_behalf_of: uuid.UUID | None = None,
    note: str | None = None,
    handover_id: uuid.UUID | None = None,
) -> None:
    """Сменить менеджера и добавить строку ленты в сессию действия. `by_user_id` None — отпустил
    проход «ничьих» дел (`handover.py`)."""
    handover_id = handover_id or uuid.uuid4()
    session.add(
        SalesHandover(
            id=handover_id,
            inquiry_id=row.id,
            from_user_id=row.manager_user_id,
            to_user_id=to_user_id,
            by_user_id=by_user_id,
            on_behalf_of_user_id=on_behalf_of,
            note_ciphertext=encrypt_field(note, _note_aad(handover_id)) if note else None,
        )
    )
    row.manager_user_id = to_user_id


def _may_assign(
    actor: SalesActor,
    department: SalesDepartment,
    previous: uuid.UUID | None,
    target: uuid.UUID | None,
) -> uuid.UUID | None:
    """Вправе ли сменить ответственного; возвращает, за кого действует (None — за себя)."""
    if actor.can(SalesPermission.ASSIGN, department):
        return actor.on_behalf_of(SalesPermission.ASSIGN, department)
    on_behalf_of = require(actor, SalesPermission.WORK, department)
    if previous is None and target == actor.user_id:
        return on_behalf_of  # «Взять себе»
    if previous == actor.user_id:
        return None  # своё передаёт или снимает сам менеджер
    absent = {
        grant.absent_user_id
        for grant in actor.deputy_for
        if grant.department is department and SalesPermission.WORK in grant.permissions
    }
    if previous in absent:
        return previous  # заместитель — «за» менеджера
    raise forbidden("Only the head assigns someone else's inquiry")


async def assign_inquiry_manager(
    actor: SalesActor,
    inquiry_id: uuid.UUID,
    manager_user_id: uuid.UUID | None,
    *,
    note: str | None = None,
) -> InquiryRead:
    """«Назначить» и «Передать…» открытый запрос сотруднику его отдела; None — снять
    (запрос уходит в «Без ответственного»)."""
    await sales_config(actor)
    note = clean_note(note)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        require_open(row)
        if row.manager_user_id == manager_user_id:
            return await build_read(session, actor, row)
        department, previous = row.department, row.manager_user_id
    on_behalf_of = _may_assign(actor, department, previous, manager_user_id)
    if manager_user_id is not None:
        await check_manager(manager_user_id, department)
    handover_id = uuid.uuid4()
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id)
        require_open(row)
        if row.manager_user_id == manager_user_id:  # тот же ответ параллельного нажатия
            return await build_read(session, actor, row)
        if row.manager_user_id != previous:
            raise invalid_transition("The inquiry changed hands meanwhile")
        write_handover(
            session,
            row,
            manager_user_id,
            by_user_id=actor.user_id,
            on_behalf_of=on_behalf_of,
            note=note,
            handover_id=handover_id,
        )
        await session.flush()
        read = await build_read(session, actor, row)
    logger.info(
        "sales.inquiry_manager_assigned",
        inquiry_id=str(inquiry_id),
        handover_id=str(handover_id),
        from_user_id=str(previous) if previous else None,
        manager_user_id=str(manager_user_id) if manager_user_id else None,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(on_behalf_of) if on_behalf_of else None,
        with_note=note is not None,
    )
    return read


async def take_inquiry(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryRead:
    """«Взять себе» — запрос из «Без ответственного»; чужой взять — только с `assign`."""
    return await assign_inquiry_manager(actor, inquiry_id, actor.user_id)


async def list_unassigned(
    actor: SalesActor, *, department: SalesDepartment | None = None
) -> list[UnassignedRead]:
    """Очередь «Без ответственного» видимых отделов: открытые запросы без менеджера, самый
    старый сверху."""
    await sales_config(actor)
    departments: Collection[SalesDepartment] = actor.visible_departments
    if department is not None:
        departments = set(departments) & {department}
    if not departments:
        return []
    query = (
        select(SalesInquiry)
        .where(
            SalesInquiry.department.in_(departments),
            SalesInquiry.manager_user_id.is_(None),
            SalesInquiry.status.not_in(FINAL_STATUSES),
        )
        .order_by(SalesInquiry.received_at)
        .limit(_QUEUE_LIMIT)
    )
    now = utc_now()
    async with session_scope() as session:
        rows = list(await session.scalars(query))
        reads = await list_reads(session, actor, rows)
    return [
        UnassignedRead(
            inquiry=read, waiting_seconds=max(0, int((now - read.received_at).total_seconds()))
        )
        for read in reads
    ]


async def list_handovers(actor: SalesActor, inquiry_id: uuid.UUID) -> list[HandoverRead]:
    """Смены ответственного запроса по времени — строки ленты. Заметку преемнику видит только
    тот, кто ведёт отдел: «смотрит» и бухгалтер переписки не читают (spec 0108 §3)."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        show_note = actor.can_edit(row.department)
        handovers = await session.scalars(
            select(SalesHandover)
            .where(SalesHandover.inquiry_id == row.id)
            .order_by(SalesHandover.created_at)
        )
        return [
            HandoverRead(
                id=item.id,
                inquiry_id=item.inquiry_id,
                from_user_id=item.from_user_id,
                to_user_id=item.to_user_id,
                by_user_id=item.by_user_id,
                on_behalf_of_user_id=item.on_behalf_of_user_id,
                note=(
                    decrypt_field(item.note_ciphertext, _note_aad(item.id))
                    if show_note and item.note_ciphertext is not None
                    else None
                ),
                created_at=item.created_at,
            )
            for item in handovers
        ]
