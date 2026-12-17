"""Журнал выгрузок «Продаж» (spec 0108 §3): каждая выгрузка файлом — строка журнала изменений.

Персональные данные (список гостей, клиенты и контакты, вложение) выгружает полномочие
`export_pd`, обзор с суммами — `finance`; без него — ERR-SALES-006, и строки нет. Строка
журнала (spec 0041) — кто, когда, что и сколько строк, без содержимого; живёт срок журнала.
Файл собирает вызывающий (кабинет #1513–#1515) после `record_export` — отказ ничего не отдаёт.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Final

from hospitality.modules.sales.access import require, require_any, sales_config
from hospitality.modules.sales.handover_schemas import (
    EXPORT_PERMISSIONS,
    EXPORTS_LOOKBACK_DAYS,
    ExportKind,
    ExportRead,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.sales_access import SalesDepartment
from hospitality.platform.staff_actions import (
    StaffAction,
    StaffActionRecord,
    list_actor_actions,
    record_staff_action,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

EXPORT_ACTIONS: Final[dict[ExportKind, StaffAction]] = {
    ExportKind.GUESTS: StaffAction.SALES_EXPORT_GUESTS,
    ExportKind.CLIENTS: StaffAction.SALES_EXPORT_CLIENTS,
    ExportKind.ATTACHMENT: StaffAction.SALES_EXPORT_ATTACHMENT,
    ExportKind.FINANCE: StaffAction.SALES_EXPORT_FINANCE,
}
_KIND_BY_ACTION: Final = {action: kind for kind, action in EXPORT_ACTIONS.items()}


async def record_export(
    actor: SalesActor, kind: ExportKind, rows: int, *, department: SalesDepartment | None = None
) -> None:
    """Разрешить выгрузку и записать её в журнал. `department` None — клиенты общие для
    отделов: полномочие хоть в одном. Заместитель выгружает полномочием замещаемого; строка
    журнала называет того, кто скачал, «за кого» — в логе."""
    await sales_config(actor)
    permission = EXPORT_PERMISSIONS[kind]
    on_behalf_of: uuid.UUID | None = None
    if department is not None:
        on_behalf_of = require(actor, permission, department)
    else:
        require_any(actor, permission)
    async with session_scope() as session:
        record_staff_action(
            session, actor.staff, StaffActionRecord(action=EXPORT_ACTIONS[kind], rows_count=rows)
        )
    logger.info(
        "sales.exported",
        kind=kind.value,
        department=department.value if department else None,
        rows_count=rows,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(on_behalf_of) if on_behalf_of else None,
    )


async def list_exports(user_id: uuid.UUID) -> list[ExportRead]:
    """Выгрузки сотрудника за 30 дней — для «Передать дела»; право спрашивает вызывающий."""
    since = utc_now() - timedelta(days=EXPORTS_LOOKBACK_DAYS)
    rows = await list_actor_actions(user_id, frozenset(EXPORT_ACTIONS.values()), since=since)
    return [
        ExportRead(
            kind=_KIND_BY_ACTION[row.action], occurred_at=row.occurred_at, rows_count=row.rows_count
        )
        for row in rows
    ]
