"""Замещение (spec 0108 §4): кто, кого, в каком отделе, с какого по какой день отеля и какими
полномочиями.

Назначает руководитель отдела (своё полномочие `assign`, не заместителя: цепочек замещений нет)
или менеджер отеля — ему отметка раздела не нужна; руководитель назначает и себе. Полномочия
не шире, чем у замещаемого в этом отделе; дольше `substitution_max_days` — нельзя. На срок
заместитель действует полномочиями замещаемого: `load_sales_actor` собирает действующие
замещения в `SalesActor.deputy_for` на каждый запрос кабинета, по дню отеля, — поэтому срок
кончается сам, без чьего-либо нажатия, а сузившаяся отметка замещаемого сужает и замещение.
В журнале действия — «за {кого}» (`on_behalf_of_user_id`).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    forbidden,
    hotel_today,
    load_config,
    not_found,
)
from hospitality.modules.sales.models import SalesSubstitution
from hospitality.modules.sales.schemas import DeputyGrant, SalesActor
from hospitality.modules.sales.work_schemas import SubstitutionCreate, SubstitutionRead
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.staff_sales_access import load_member_sales_access
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_LIST_LIMIT: Final = 200


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


async def _section(actor: SalesActor) -> TenantConfig:
    """Раздел включён; действует сотрудник с отметкой или менеджер отеля."""
    config = await load_config()
    if not (actor.access.has_any or actor.hotel_manager):
        raise not_found("Sales section")
    return config


def _may_manage(actor: SalesActor, department: SalesDepartment) -> bool:
    return actor.hotel_manager or actor.access.has(SalesPermission.ASSIGN, department)


def _require_manage(actor: SalesActor, department: SalesDepartment) -> None:
    if _may_manage(actor, department):
        return
    if actor.can_view(department):
        raise forbidden("Only the head of the department or the hotel manager sets a deputy")
    raise not_found("Substitution")


def _read(row: SalesSubstitution) -> SubstitutionRead:
    return SubstitutionRead(
        id=row.id,
        absent_user_id=row.absent_user_id,
        deputy_user_id=row.deputy_user_id,
        department=row.department,
        starts_on=row.starts_on,
        ends_on=row.ends_on,
        permissions=frozenset(SalesPermission(p) for p in row.permissions if p in SalesPermission),
        created_by_user_id=row.created_by_user_id,
        created_at=row.created_at,
        ended_at=row.ended_at,
    )


async def set_substitution(actor: SalesActor, data: SubstitutionCreate) -> SubstitutionRead:
    """«{кто} замещает {кого} с {дата} по {дата}»: срок не в прошлом (007), не дольше нормы
    отеля, полномочия не шире, чем у замещаемого в отделе, заместитель — с отметкой раздела."""
    config = await _section(actor)
    _require_manage(actor, data.department)
    if data.ends_on < hotel_today(config):
        raise AppError(
            code=ERR_SALES_DUE_DATE_PAST, message="Substitution ends in the past", status_code=422
        )
    if data.days > config.sales.substitution_max_days:
        raise _invalid(f"A substitution lasts at most {config.sales.substitution_max_days} days")
    tenant_id = current_tenant_id()
    absent = await load_member_sales_access(data.absent_user_id, tenant_id)
    if absent is None or absent.level(data.department) is None:
        raise _invalid("The absent person does not work in this department")
    if not data.permissions <= absent.permissions(data.department):
        raise _invalid("A deputy gets no more than the absent person has")
    deputy = await load_member_sales_access(data.deputy_user_id, tenant_id)
    if deputy is None or not deputy.has_any:
        raise _invalid("The deputy has no access to the sales section")
    async with session_scope() as session:
        row = SalesSubstitution(
            absent_user_id=data.absent_user_id,
            deputy_user_id=data.deputy_user_id,
            department=data.department,
            permissions=sorted(p.value for p in data.permissions),
            starts_on=data.starts_on,
            ends_on=data.ends_on,
            created_by_user_id=actor.user_id,
        )
        session.add(row)
        await session.flush()
        read = _read(row)
    logger.info(
        "sales.substitution_set",
        substitution_id=str(read.id),
        absent_user_id=str(data.absent_user_id),
        deputy_user_id=str(data.deputy_user_id),
        department=data.department.value,
        days=data.days,
        permissions=sorted(p.value for p in data.permissions),
        actor_user_id=str(actor.user_id),
    )
    return read


async def end_substitution(actor: SalesActor, substitution_id: uuid.UUID) -> SubstitutionRead:
    """Снять замещение раньше срока; уже снятое — без изменений (P-8)."""
    await _section(actor)
    async with session_scope() as session:
        row = await session.get(SalesSubstitution, substitution_id)
        if row is None:
            raise not_found("Substitution")
        _require_manage(actor, row.department)
        if row.ended_at is None:
            row.ended_at = utc_now()
            await session.flush()
            logger.info(
                "sales.substitution_ended",
                substitution_id=str(substitution_id),
                actor_user_id=str(actor.user_id),
            )
        return _read(row)


async def list_substitutions(actor: SalesActor) -> list[SubstitutionRead]:
    """Действующие и будущие замещения: менеджеру отеля — все, руководителю — своего отдела,
    сотруднику — те, где он замещаемый или заместитель."""
    config = await _section(actor)
    today = hotel_today(config)
    async with session_scope() as session:
        rows = await session.scalars(
            select(SalesSubstitution)
            .where(SalesSubstitution.ended_at.is_(None), SalesSubstitution.ends_on >= today)
            .order_by(SalesSubstitution.starts_on)
            .limit(_LIST_LIMIT)
        )
        return [
            _read(row)
            for row in rows
            if _may_manage(actor, row.department)
            or actor.user_id in (row.absent_user_id, row.deputy_user_id)
        ]


async def active_deputies(
    session: AsyncSession, department: SalesDepartment, permission: SalesPermission, today: date
) -> set[uuid.UUID]:
    """Заместители, которые сегодня (день отеля) держат полномочие в отделе за отсутствующего, —
    с тем же пересечением с его нынешней отметкой, что у `load_sales_actor`."""
    rows = await session.scalars(
        select(SalesSubstitution).where(
            SalesSubstitution.department == department,
            SalesSubstitution.ended_at.is_(None),
            SalesSubstitution.starts_on <= today,
            SalesSubstitution.ends_on >= today,
        )
    )
    deputies: set[uuid.UUID] = set()
    for row in rows:
        if permission not in _read(row).permissions:
            continue
        absent = await load_member_sales_access(row.absent_user_id, current_tenant_id())
        if absent is not None and absent.has(permission, department):
            deputies.add(row.deputy_user_id)
    return deputies


async def load_sales_actor(staff: StaffContext) -> SalesActor:
    """`SalesActor` кабинета с действующими сегодня (день отеля) замещениями: полномочия —
    пересечение назначенных с нынешней отметкой замещаемого."""
    actor = SalesActor.from_staff(staff)
    config = await load_config(check_flag=False)
    if not config.sales_enabled:
        return actor
    today = hotel_today(config)
    async with session_scope() as session:
        rows = list(
            await session.scalars(
                select(SalesSubstitution).where(
                    SalesSubstitution.deputy_user_id == actor.user_id,
                    SalesSubstitution.ended_at.is_(None),
                    SalesSubstitution.starts_on <= today,
                    SalesSubstitution.ends_on >= today,
                )
            )
        )
    grants: list[DeputyGrant] = []
    for row in rows:
        absent = await load_member_sales_access(row.absent_user_id, current_tenant_id())
        if absent is None:
            continue
        permissions = _read(row).permissions & absent.permissions(row.department)
        if permissions:
            grants.append(
                DeputyGrant(
                    absent_user_id=row.absent_user_id,
                    department=row.department,
                    permissions=permissions,
                )
            )
    return actor.model_copy(update={"deputy_for": tuple(grants)})
