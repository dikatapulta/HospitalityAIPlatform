"""«Мои дела» и дела карточки запроса (spec 0098 §8, #1514).

Вкладка «Мои дела» — просроченные и на сегодня: свои, замещаемого («за {кого}») и, у
руководителя, задачи отдела без исполнителя («Руководителю отдела»). Строка — что сделать,
запрос или клиент ссылкой, срок по поясу отеля, «Готово». «Поставить задачу» — что, когда,
кому (другому — у кого `assign`). В карточке запроса — его открытые задачи, «Поставить задачу»
с этим запросом и «Ответил клиенту», пока первого ответа нет. Данные — `modules/sales/api.py`;
тексты — запись founder-review PR этой задачи.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.humanize import duration_label_ru, month_day_ru
from hospitality.staff_portal.sales_views import base_path, hotel_today

EMPTY_TASKS: Final = "На сегодня дел нет."
FOR_HEADS: Final = "Руководителю отдела"
BEHALF: Final = "за {name}"
DUE_TODAY: Final = "до {time}"
DUE_PAST: Final = "просрочено с {when}"
FIRST_REPLY_HINT: Final = (
    "Ответили по телефону, в мессенджере или письмом не из раздела — отметьте. "
    "Задача «Ответить клиенту» закроется."
)
FIRST_REPLY_DONE: Final = "Первый ответ: {when}, через {time} рабочего времени"
TASK_TIME_HINT: Final = "Без времени — к концу рабочего дня"


def _due(read: sales_api.TaskRead, config: TenantConfig) -> str:
    local = read.due_at.astimezone(config.tzinfo)
    if read.overdue:
        return DUE_PAST.format(when=f"{month_day_ru(local.date())}, {local:%H:%M}")
    if local.date() == hotel_today(config):
        return DUE_TODAY.format(time=f"{local:%H:%M}")
    return f"{month_day_ru(local.date())}, {local:%H:%M}"


def task_row(
    read: sales_api.TaskRead,
    *,
    config: TenantConfig,
    base: str,
    names: dict[uuid.UUID, str],
    clients: dict[uuid.UUID, str],
) -> dict[str, Any]:
    subject: dict[str, str] | None = None
    if read.inquiry_id is not None and read.inquiry_label is not None:
        subject = {"label": read.inquiry_label, "href": f"{base}/inquiries/{read.inquiry_id}"}
    elif read.client_id is not None:
        subject = {
            "label": clients.get(read.client_id, "Клиент"),
            "href": f"{base}/clients/{read.client_id}",
        }
    who = ""
    if read.for_heads:
        who = FOR_HEADS
    elif read.behalf_of is not None:
        who = BEHALF.format(name=names.get(read.behalf_of, "коллегу"))
    return {
        "id": str(read.id),
        "label": read.label,
        "subject": subject,
        "due": _due(read, config),
        "overdue": read.overdue,
        "who": who,
        "closable": read.closable,
    }


def _assignees(
    actor: sales_api.SalesActor, members: list[Any], department: sales_api.SalesDepartment | None
) -> list[dict[str, str]]:
    """«Кому» — у кого `assign`: сотрудники отдела (или отделов, где автор назначает)."""
    departments = [department] if department is not None else list(sales_api.SalesDepartment)
    assignable = [d for d in departments if actor.can(sales_api.SalesPermission.ASSIGN, d)]
    if not assignable:
        return []
    return [
        {"value": str(m.user_id), "label": m.display_name}
        for m in members
        if m.user_id != actor.user_id and any(m.sales_access.can_edit(d) for d in assignable)
    ]


async def tasks_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    *,
    text: str | None = None,
) -> dict[str, Any]:
    """Вкладка «Мои дела». `text` — заготовка дела из новости города («Поручить менеджеру»):
    форма «Поставить задачу» тогда открыта сразу."""
    mine = await sales_api.list_my_tasks(actor)
    members = await list_tenant_members(staff.tenant_id)
    names = {m.user_id: m.display_name for m in members}
    clients = {c.id: c.name for c in await sales_api.list_clients(actor)}
    base = base_path(staff)

    def rows(reads: list[sales_api.TaskRead]) -> list[dict[str, Any]]:
        return [
            task_row(read, config=config, base=base, names=names, clients=clients) for read in reads
        ]

    return {
        "task_sections": [
            {"title": "Просрочено", "rows": rows(mine.overdue)},
            {"title": "Сегодня", "rows": rows(mine.today)},
        ],
        "tasks_empty": EMPTY_TASKS if not mine.overdue and not mine.today else None,
        "task_form": _form(actor, members, None, config, text=text)
        if actor.works_anywhere
        else None,
    }


def _form(
    actor: sales_api.SalesActor,
    members: list[Any],
    department: sales_api.SalesDepartment | None,
    config: TenantConfig,
    *,
    text: str | None = None,
) -> dict[str, Any]:
    return {
        "text": text or "",
        "open": text is not None,
        "today": hotel_today(config).isoformat(),
        "assignees": _assignees(actor, members, department),
        "time_hint": TASK_TIME_HINT,
    }


async def card_tasks_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    read: sales_api.InquiryRead,
) -> dict[str, Any]:
    """Блок «Дела» карточки запроса и «Ответил клиенту»."""
    reads = await sales_api.list_subject_tasks(actor, inquiry_id=read.id)
    members = await list_tenant_members(staff.tenant_id)
    names = {m.user_id: m.display_name for m in members}
    base = base_path(staff)
    editable = read.editable and read.status not in {
        sales_api.InquiryStatus.CLOSED,
        sales_api.InquiryStatus.LOST,
        sales_api.InquiryStatus.TRANSFERRED,
    }
    first_reply = None
    if read.first_reply_at is not None:
        local = read.first_reply_at.astimezone(config.tzinfo)
        seconds = sales_api.working_seconds(
            read.received_at, read.first_reply_at, config.sales.working_hours, config.tzinfo
        )
        first_reply = FIRST_REPLY_DONE.format(
            when=f"{month_day_ru(local.date())}, {local:%H:%M}",
            time=duration_label_ru(max(seconds, 60)),
        )
    return {
        "card_tasks": [
            task_row(r, config=config, base=base, names=names, clients={}) for r in reads
        ],
        "card_task_form": _form(actor, members, read.department, config) if editable else None,
        "first_reply": first_reply,
        "can_first_reply": editable and read.first_reply_at is None,
        "first_reply_hint": FIRST_REPLY_HINT,
    }
