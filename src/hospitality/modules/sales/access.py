"""Кто видит и кто правит в «Продажах» (spec 0098 §9), коды ошибок модуля.

Раздел открывает отметка `sales_access` (`platform/sales_access.py`), а не уровень: без отметки,
при выключенном `TenantConfig.sales_enabled` и для запроса чужого отдела — ERR-SALES-001 (404),
как несуществующее: чужое не подтверждается. Свой отдел или «смотрит», но действие не по
отметке — ERR-SALES-006 (403): видит, а правит не он. Чужой отдел видит только связанный запрос
и только на чтение. Изоляцию отелей держит RLS (P-4).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import current_tenant_id

ERR_SALES_NOT_FOUND: Final = "ERR-SALES-001"
ERR_SALES_INVALID_TRANSITION: Final = "ERR-SALES-002"
ERR_SALES_FORBIDDEN: Final = "ERR-SALES-006"
ERR_SALES_DUE_DATE_PAST: Final = "ERR-SALES-007"
ERR_SALES_SETTING_MISSING: Final = "ERR-SALES-008"
# Коммерческое предложение (spec 0106 §7); 031 заменил прежний смысл 003 — тот не выдаётся.
ERR_SALES_QUOTE_NOT_DRAFT: Final = "ERR-SALES-030"
ERR_SALES_QUOTE_NOT_APPROVED: Final = "ERR-SALES-031"
ERR_SALES_QUOTE_OWN_APPROVAL: Final = "ERR-SALES-032"
ERR_SALES_QUOTE_EXPIRED: Final = "ERR-SALES-033"
ERR_SALES_LETTERHEAD_MISSING: Final = "ERR-SALES-034"
ERR_SALES_QUOTE_EXPIRY_FAILED: Final = "ERR-SALES-035"


def not_found(what: str = "Inquiry") -> AppError:
    return AppError(code=ERR_SALES_NOT_FOUND, message=f"{what} not found", status_code=404)


def invalid_transition(message: str) -> AppError:
    return AppError(code=ERR_SALES_INVALID_TRANSITION, message=message, status_code=409)


def forbidden(message: str) -> AppError:
    return AppError(code=ERR_SALES_FORBIDDEN, message=message, status_code=403)


def setting_missing(message: str) -> AppError:
    return AppError(code=ERR_SALES_SETTING_MISSING, message=message, status_code=409)


async def sales_config(actor: SalesActor) -> TenantConfig:
    """Конфиг отеля, если раздел у него включён и у сотрудника есть отметка; иначе 001."""
    async with session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    if not config.sales_enabled or not actor.access.has_any:
        raise not_found("Sales section")
    return config


def hotel_today(config: TenantConfig) -> date:
    return utc_now().astimezone(config.tzinfo).date()


def require_edit(actor: SalesActor, department: SalesDepartment) -> None:
    """Править отдел: свой отдел — 006, если только смотрит; чужой — 001."""
    if actor.access.can_edit(department):
        return
    if actor.access.can_view(department):
        raise forbidden("Sales access mark allows viewing only")
    raise not_found()


def can_approve_price(actor: SalesActor, department: SalesDepartment) -> bool:
    """Полномочие «утверждать цену» (spec 0108 §3): пока полномочий нет (Н-1) — руководитель."""
    return actor.access.is_head(department)


def require_approver(actor: SalesActor, department: SalesDepartment) -> None:
    require_edit(actor, department)
    if not can_approve_price(actor, department):
        raise forbidden("Only a price approver of the department may do this")


def require_any_edit(actor: SalesActor) -> None:
    """Клиенты общие для отделов: правит сотрудник любого из них, «смотрит» — нет (006)."""
    if not actor.access.departments:
        raise forbidden("Sales access mark allows viewing only")


async def load_inquiry(
    session: AsyncSession, actor: SalesActor, inquiry_id: uuid.UUID, *, edit: bool = False
) -> SalesInquiry:
    """Запрос, который сотрудник видит (свой отдел, «смотрит» или связанный с видимым), и при
    `edit` — правит (только свой отдел)."""
    row = await session.get(SalesInquiry, inquiry_id)
    if row is None:
        raise not_found()
    if actor.access.can_view(row.department):
        if edit:
            require_edit(actor, row.department)
        return row
    if row.linked_inquiry_id is not None:
        linked = await session.get(SalesInquiry, row.linked_inquiry_id)
        if linked is not None and actor.access.can_view(linked.department):
            if edit:
                raise forbidden("A linked inquiry of another department is read-only")
            return row
    raise not_found()
