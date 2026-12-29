"""Кто видит и кто что делает в «Продажах» (spec 0098 §9, spec 0108 §3), коды ошибок модуля.

Раздел открывает отметка `sales_access` (`platform/sales_access.py`), а не уровень: без отметки,
при выключенном `TenantConfig.sales_enabled` и для запроса чужого отдела — ERR-SALES-001 (404),
как несуществующее: чужое не подтверждается. Отдел виден, но полномочия на действие нет —
ERR-SALES-006 (403). Полномочие спрашивают у `SalesActor.can`: своё или замещаемого. Чужой
отдел по связанному запросу видит только карточку связи (`link_card.py`). Изоляцию отелей
держит RLS (P-4).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import is_open
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import current_tenant_id

ERR_SALES_NOT_FOUND: Final = "ERR-SALES-001"
ERR_SALES_INVALID_TRANSITION: Final = "ERR-SALES-002"
ERR_SALES_FORBIDDEN: Final = "ERR-SALES-006"
ERR_SALES_DUE_DATE_PAST: Final = "ERR-SALES-007"
ERR_SALES_SETTING_MISSING: Final = "ERR-SALES-008"
ERR_SALES_AVAILABILITY_UNCHECKED: Final = "ERR-SALES-009"
ERR_SALES_MERGE_REFUSED: Final = "ERR-SALES-010"
ERR_SALES_ROLE_CLIENT: Final = "ERR-SALES-011"
# Коммерческое предложение (spec 0106 §7); 031 заменил прежний смысл 003 — тот не выдаётся.
ERR_SALES_QUOTE_NOT_DRAFT: Final = "ERR-SALES-030"
ERR_SALES_QUOTE_NOT_APPROVED: Final = "ERR-SALES-031"
ERR_SALES_QUOTE_OWN_APPROVAL: Final = "ERR-SALES-032"
ERR_SALES_QUOTE_EXPIRED: Final = "ERR-SALES-033"
ERR_SALES_LETTERHEAD_MISSING: Final = "ERR-SALES-034"
ERR_SALES_QUOTE_EXPIRY_FAILED: Final = "ERR-SALES-035"
# Деньги (spec 0107 §7).
ERR_SALES_OVER_ALLOCATED: Final = "ERR-SALES-040"
ERR_SALES_RECEIPT_SETTLED: Final = "ERR-SALES-041"
ERR_SALES_POSSIBLE_DUPLICATE: Final = "ERR-SALES-042"
ERR_SALES_ALLOCATION_CONFIRMED: Final = "ERR-SALES-043"
ERR_SALES_REFUND_WITHOUT_MONEY: Final = "ERR-SALES-044"
# Ссылка на оплату вехи (spec 0100 §6): этой вехе она не выпускается.
ERR_SALES_LINK_REFUSED: Final = "ERR-SALES-045"


def not_found(what: str = "Inquiry") -> AppError:
    return AppError(code=ERR_SALES_NOT_FOUND, message=f"{what} not found", status_code=404)


def invalid_transition(message: str) -> AppError:
    return AppError(code=ERR_SALES_INVALID_TRANSITION, message=message, status_code=409)


def forbidden(message: str) -> AppError:
    return AppError(code=ERR_SALES_FORBIDDEN, message=message, status_code=403)


def money_conflict(code: str, message: str) -> AppError:
    """Деньги (ERR-SALES-040…045): состояние поступления или вехи не даёт действия — 409."""
    return AppError(code=code, message=message, status_code=409)


def merge_refused(message: str) -> AppError:
    """Объединение невозможно (§7): разные отделы, закрытый или обезличенный запрос, у обоих
    своя часть, которая не сливается (версии предложения, вехи, список гостей), разные
    реквизиты клиентов — 409."""
    return AppError(code=ERR_SALES_MERGE_REFUSED, message=message, status_code=409)


def setting_missing(message: str) -> AppError:
    return AppError(code=ERR_SALES_SETTING_MISSING, message=message, status_code=409)


def role_client_unknown(role: str) -> AppError:
    """Роль сделки названа клиентом, которого в отеле нет: чужой, стёртый, опечатка id."""
    return AppError(
        code=ERR_SALES_ROLE_CLIENT, message=f"{role} is not a client of this hotel", status_code=422
    )


async def load_config(*, check_flag: bool = True) -> TenantConfig:
    async with session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    if check_flag and not config.sales_enabled:
        raise not_found("Sales section")
    return config


async def sales_config(actor: SalesActor) -> TenantConfig:
    """Конфиг отеля, если раздел у него включён и у сотрудника есть отметка; иначе 001."""
    config = await load_config()
    if not actor.access.has_any:
        raise not_found("Sales section")
    return config


def require_open(row: SalesInquiry) -> None:
    if not is_open(row.status):
        raise invalid_transition(f"Inquiry is {row.status.value}")


def hotel_today(config: TenantConfig) -> date:
    return utc_now().astimezone(config.tzinfo).date()


def require(
    actor: SalesActor, permission: SalesPermission, department: SalesDepartment
) -> uuid.UUID | None:
    """Полномочие в отделе: видит, но нет полномочия — 006; отдела не видит — 001.
    Возвращает, за кого действует заместитель (None — своим полномочием)."""
    if actor.can(permission, department):
        return actor.on_behalf_of(permission, department)
    if actor.can_view(department):
        raise forbidden(f"Sales access does not allow {permission.value}")
    raise not_found()


def require_edit(actor: SalesActor, department: SalesDepartment) -> uuid.UUID | None:
    """`work` в отделе; возвращает, за кого действует заместитель."""
    return require(actor, SalesPermission.WORK, department)


def require_any(actor: SalesActor, permission: SalesPermission) -> uuid.UUID | None:
    """Общее для отделов (клиенты, реквизиты): полномочие хоть в одном отделе, иначе 006.
    Своё полномочие в любом отделе важнее замещения: тогда None."""
    departments = [d for d in SalesDepartment if actor.can(permission, d)]
    if not departments:
        raise forbidden(f"Sales access does not allow {permission.value}")
    behalf = [actor.on_behalf_of(permission, d) for d in departments]
    return None if None in behalf else behalf[0]


def acting(
    actor: SalesActor,
    department: SalesDepartment | None = None,
    permission: SalesPermission = SalesPermission.WORK,
) -> dict[str, str | None]:
    """Поля лога «кто и за кого» (spec 0108 §4): действие заместителя пишется от имени
    отсутствующего. Без отдела — общее для отделов (клиенты, реквизиты), как `require_any`."""
    if department is not None:
        behalf = actor.on_behalf_of(permission, department)
    elif any(actor.access.has(permission, d) for d in SalesDepartment):
        behalf = None
    else:
        behalf = next(
            (b for d in SalesDepartment if (b := actor.on_behalf_of(permission, d)) is not None),
            None,
        )
    return {
        "actor_user_id": str(actor.user_id),
        "on_behalf_of_user_id": str(behalf) if behalf is not None else None,
    }


def can_approve_price(actor: SalesActor, department: SalesDepartment) -> bool:
    """Полномочие «утверждать цену» (spec 0108 §3): своё или замещаемого."""
    return actor.can(SalesPermission.APPROVE_PRICE, department)


def require_approver(actor: SalesActor, department: SalesDepartment) -> uuid.UUID | None:
    """Утверждать или возвращать версию предложения: `approve_price` в отделе, иначе 006.
    Возвращает, за кого действует заместитель."""
    require_edit(actor, department)
    return require(actor, SalesPermission.APPROVE_PRICE, department)


def require_any_edit(actor: SalesActor) -> None:
    """Клиенты общие для отделов: правит ведущий любого из них, «смотрит» — нет (006)."""
    require_any(actor, SalesPermission.WORK)


async def lock_row(
    session: AsyncSession, key: InstrumentedAttribute[uuid.UUID], row_id: uuid.UUID
) -> None:
    """Строка под `FOR UPDATE` до чтения «что уже есть»: две одновременные первые записи
    (отметка «Проверено в PMS», реквизиты, смена ответственного) идут по одной, и вторая видит
    первую — повтор без изменений, а не 500 на UNIQUE или две строки журнала (P-8). Чужая
    строка RLS не видна — блокировать нечего, дальше ответит 001."""
    await session.scalar(select(key).where(key == row_id).with_for_update())


async def load_inquiry(
    session: AsyncSession,
    actor: SalesActor,
    inquiry_id: uuid.UUID,
    *,
    edit: bool = False,
    need: SalesPermission | None = None,
) -> SalesInquiry:
    """Запрос отдела, который сотрудник видит; при `edit` — ведёт (`work`), при `need` — с этим
    полномочием. Связанный запрос чужого отдела здесь не открывается — только карточка связи."""
    row = await session.get(SalesInquiry, inquiry_id)
    if row is None or not actor.can_view(row.department):
        raise not_found()
    if edit:
        require_edit(actor, row.department)
    if need is not None:
        require(actor, need, row.department)
    return row
