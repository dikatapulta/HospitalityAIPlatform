"""Экраны «Продаж»: вкладки «Запросы» и «Клиенты», общее страницы (spec 0098 §4, §7; #1513).
Вкладка «Деньги» (#1642) — `sales_money.py`; здесь — только её место среди вкладок.

Данные — только через `modules/sales/api.py`; здесь — строки экрана по-русски. «Ждут ответа» —
новый запрос без первого ответа; «Нерабочее время» — пришёл вне рабочего времени отдела по
поясу отеля (`TenantConfig.sales.working_hours`); «Без ответственного» — открытый без
менеджера, самый старый сверху. Ожидание — в рабочем времени отдела, «дольше нормы» — сверх
`first_reply_minutes` (#1514); счёт — `sales_api.working_seconds`, тот же, что у задачи
«Ответить клиенту». Карточки запроса и клиента — `sales_card.py`, «Мои дела» —
`sales_tasks_view.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import duration_label_ru, month_day_ru, plural
from hospitality.staff_portal import sales

TAB_INQUIRIES: Final = "inquiries"
TAB_CLIENTS: Final = "clients"
TAB_MONEY: Final = "money"
TAB_TASKS: Final = "tasks"
TAB_OVERVIEW: Final = "overview"
# «Входящие без запроса» — письма ящиков отделов, которые не легли в запрос (`sales_mail.py`).
TAB_INBOX: Final = "inbox"
# «Новости города» (spec 0100 §7) — `sales_news.py`, при `ENABLE_SALES_NEWS`.
TAB_NEWS: Final = "news"
_TABS: Final = (
    (TAB_TASKS, "Мои дела", "/tasks"),
    (TAB_INQUIRIES, "Запросы", ""),
    (TAB_INBOX, "Входящие", "/inbox"),
    (TAB_CLIENTS, "Клиенты", "/clients"),
    (TAB_MONEY, "Деньги", "/money"),
    (TAB_NEWS, "Новости города", "/news"),
    (TAB_OVERVIEW, "Обзор", "/overview"),
)

SHOW_ALL: Final = "all"
SHOW_WAITING: Final = "waiting"
SHOW_OFF_HOURS: Final = "offhours"
SHOW_MINE: Final = "mine"
SHOW_UNASSIGNED: Final = "unassigned"
FILTERS: Final = (
    (SHOW_ALL, "Все"),
    (SHOW_WAITING, "Ждут ответа"),
    (SHOW_OFF_HOURS, "Нерабочее время"),
    (SHOW_MINE, "Мои"),
    (SHOW_UNASSIGNED, "Без ответственного"),
)
CLIENT_FILTERS: Final = (
    ("", "Все"),
    (sales_api.ClientKind.COMPANY.value, "Компании"),
    (sales_api.ClientKind.AGENCY.value, "Агентства"),
    (sales_api.ClientKind.PRIVATE.value, "Частные"),
)
EMPTY_INQUIRIES: Final = "Здесь пусто: все запросы разобраны."
EMPTY_CLIENTS: Final = "Клиентов пока нет. Добавьте первого или загрузите список отдела."
NO_MANAGER: Final = "Менеджер не назначен"
WAITING: Final = "ждёт {time}"
OVER_NORM: Final = "дольше нормы"
OFF_HOURS: Final = "нерабочее время"
FEW_ROOMS: Final = "меньше {n} номеров"
_DAY_SECONDS: Final = 86_400
_FINAL: Final = frozenset(
    {
        sales_api.InquiryStatus.CLOSED,
        sales_api.InquiryStatus.LOST,
        sales_api.InquiryStatus.TRANSFERRED,
    }
)
# Строка поиска — отбор, а не данные: длиннее — обрезается.
MAX_SEARCH: Final = 120


@dataclass(frozen=True)
class InquiryQuery:
    show: str = SHOW_ALL
    source: sales_api.InquirySource | None = None
    kind: sales_api.InquiryKind | None = None


def money(value: Decimal | None) -> str:
    """«1 250 000 ₸», копейки — только когда они есть; None — «не посчитана»."""
    if value is None:
        return "не посчитана"
    whole = value == value.to_integral_value()
    text = f"{value:,.0f}" if whole else f"{value:,.2f}"
    return text.replace(",", "\u202f").replace(".", ",") + "\u00a0₸"


def day(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def stay(check_in: date | None, check_out: date | None) -> str:
    if check_in is None or check_out is None:
        return "даты не названы"
    nights = (check_out - check_in).days
    return (
        f"{month_day_ru(check_in)} — {month_day_ru(check_out)}, "
        f"{nights} {plural(nights, 'ночь', 'ночи', 'ночей')}"
    )


def waited(seconds: int) -> str:
    """«40 мин», «5 ч», «3 дн.» — сколько ждёт запрос."""
    if seconds >= 2 * _DAY_SECONDS:
        return f"{seconds // _DAY_SECONDS} дн."
    return duration_label_ru(seconds)


def moment(value: datetime, config: TenantConfig) -> str:
    local = value.astimezone(config.tzinfo)
    return f"{month_day_ru(local.date())}, {local:%H:%M}"


def hotel_today(config: TenantConfig) -> date:
    """Сегодня по поясу отеля: срок вехи и предложения — день отеля (spec 0106 §4)."""
    return utc_now().astimezone(config.tzinfo).date()


def off_hours(received_at: datetime, config: TenantConfig) -> bool:
    """Запрос пришёл вне рабочего времени отдела — по поясу отеля (spec 0098 §8)."""
    return sales_api.is_off_hours(received_at, config.sales.working_hours, config.tzinfo)


def is_waiting(read: sales_api.InquiryRead) -> bool:
    return read.status is sales_api.InquiryStatus.NEW and read.awaits_first_reply


def is_open(read: sales_api.InquiryRead) -> bool:
    return read.status not in _FINAL


def is_unassigned(read: sales_api.InquiryRead) -> bool:
    return read.manager_user_id is None and is_open(read)


async def member_names(staff: StaffContext) -> dict[uuid.UUID, str]:
    return {m.user_id: m.display_name for m in await list_tenant_members(staff.tenant_id)}


def client_names(clients: Iterable[sales_api.ClientRead]) -> dict[uuid.UUID, str]:
    return {client.id: client.name for client in clients}


def base_path(staff: StaffContext) -> str:
    return f"/staff/{staff.tenant_slug}/sales"


def page_context(
    staff: StaffContext, actor: sales_api.SalesActor, config: TenantConfig, tab: str
) -> dict[str, Any]:
    """Шапка, вкладки и плашка учебного режима — у каждой вкладки раздела."""
    base = base_path(staff)
    return {
        "page_title": sales.NAV_TITLE,
        "page_sub": sales.PAGE_SUB,
        "tenant_name": staff.tenant_name,
        "training_notice": sales.training_notice(config),
        "tab": tab,
        "tabs": [
            {"key": key, "title": title, "href": base + tail, "current": key == tab}
            for key, title, tail in _TABS
            if (key != TAB_MONEY or sales.money_departments(actor))
            and (key != TAB_TASKS or actor.works_anywhere or _heads_any(actor))
            and (key != TAB_INBOX or actor.works_anywhere)
            and (key != TAB_NEWS or sales_api.news_enabled())
            and (key != TAB_OVERVIEW or _finance_any(actor))
        ],
        "base": base,
        "actions_endpoint": f"/staff/{staff.tenant_slug}/api/sales",
        "can_work": actor.works_anywhere,
        "group_min_rooms": config.sales.group_min_rooms,
    }


def _finance_any(actor: sales_api.SalesActor) -> bool:
    return any(actor.can(sales_api.SalesPermission.FINANCE, d) for d in sales_api.SalesDepartment)


def _heads_any(actor: sales_api.SalesActor) -> bool:
    return any(actor.can(sales_api.SalesPermission.ASSIGN, d) for d in sales_api.SalesDepartment)


def _matches(
    read: sales_api.InquiryRead,
    query: InquiryQuery,
    actor: sales_api.SalesActor,
    config: TenantConfig,
) -> bool:
    if query.source is not None and read.source is not query.source:
        return False
    if query.kind is not None and read.kind is not query.kind:
        return False
    return {
        SHOW_ALL: True,
        SHOW_WAITING: is_waiting(read),
        SHOW_OFF_HOURS: off_hours(read.received_at, config),
        SHOW_MINE: read.manager_user_id == actor.user_id,
        SHOW_UNASSIGNED: is_unassigned(read),
    }[query.show]


def inquiry_row(
    read: sales_api.InquiryRead,
    *,
    base: str,
    config: TenantConfig,
    clients: dict[uuid.UUID, str],
    names: dict[uuid.UUID, str],
    now: datetime,
) -> dict[str, Any]:
    marks: list[str] = []
    if is_waiting(read) or is_unassigned(read):
        hours = config.sales.working_hours
        seconds = sales_api.working_seconds(read.received_at, now, hours, config.tzinfo)
        marks.append(WAITING.format(time=waited(seconds)))
        if read.awaits_first_reply and seconds > config.sales.first_reply_minutes * 60:
            marks.append(OVER_NORM)
    if off_hours(read.received_at, config):
        marks.append(OFF_HOURS)
    if read.transfer_suggested:
        marks.append(FEW_ROOMS.format(n=config.sales.group_min_rooms))
    client = clients.get(read.client_id) if read.client_id is not None else None
    manager = names.get(read.manager_user_id) if read.manager_user_id is not None else None
    return {
        "id": str(read.id),
        "href": f"{base}/inquiries/{read.id}",
        "label": read.label,
        "client": client or "Клиент не выбран",
        "summary": read.summary,
        "status": sales.STATUS_LABELS[read.status],
        "badge": sales.STATUS_BADGES[read.status],
        "stay": stay(read.check_in, read.check_out),
        "rooms": read.rooms_count,
        "kind": sales.KIND_LABELS[read.kind],
        "source": sales.SOURCE_LABELS[read.source],
        "department": sales.DEPARTMENT_LABELS[read.department],
        "manager": manager or NO_MANAGER,
        "marks": marks,
    }


async def inquiries_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    query: InquiryQuery,
    *,
    new_client: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Вкладка «Запросы»: отборы с числом, канал и вид, строки, форма «Добавить запрос»."""
    reads = await sales_api.list_inquiries(actor)
    clients = await sales_api.list_clients(actor)
    names = await member_names(staff)
    client_map = client_names(clients)
    base = base_path(staff)
    now = utc_now()
    shown = [read for read in reads if _matches(read, query, actor, config)]
    if query.show == SHOW_UNASSIGNED:
        shown.sort(key=lambda read: read.received_at)
    counts = {
        key: sum(
            _matches(
                read, InquiryQuery(show=key, source=query.source, kind=query.kind), actor, config
            )
            for read in reads
        )
        for key, _ in FILTERS
    }
    filters = [
        {
            "key": key,
            "title": title,
            "count": counts[key],
            "current": key == query.show,
            "href": _filter_href(base, key, query),
        }
        for key, title in FILTERS
    ]
    kinds = sorted(
        {kind for d in actor.visible_departments for kind in sales_api.KINDS_BY_DEPARTMENT[d]},
        key=list(sales_api.InquiryKind).index,
    )
    return {
        "filters": filters,
        "show": query.show,
        "source_value": query.source.value if query.source else "",
        "kind_value": query.kind.value if query.kind else "",
        "sources": [{"value": s.value, "label": label} for s, label in sales.SOURCE_LABELS.items()],
        "kinds": [{"value": k.value, "label": sales.KIND_LABELS[k]} for k in kinds],
        "rows": [
            inquiry_row(read, base=base, config=config, clients=client_map, names=names, now=now)
            for read in shown
        ],
        "empty": EMPTY_INQUIRIES,
        "new_form": new_inquiry_form(actor, clients, new_client),
    }


def _filter_href(base: str, show: str, query: InquiryQuery) -> str:
    params = [f"show={show}"] if show != SHOW_ALL else []
    if query.source is not None:
        params.append(f"source={query.source.value}")
    if query.kind is not None:
        params.append(f"kind={query.kind.value}")
    return base + ("?" + "&".join(params) if params else "")


def new_inquiry_form(
    actor: sales_api.SalesActor,
    clients: Sequence[sales_api.ClientRead],
    selected: uuid.UUID | None,
) -> dict[str, Any] | None:
    """«Добавить запрос» рукой (spec 0098 §7): отделы, где сотрудник ведёт запросы."""
    departments = [d for d in sales_api.SalesDepartment if actor.can_edit(d)]
    if not departments:
        return None
    return {
        "departments": [
            {"value": d.value, "label": sales.DEPARTMENT_LABELS[d]} for d in departments
        ],
        "sources": [
            {"value": s.value, "label": sales.SOURCE_LABELS[s]}
            for s in (
                sales_api.InquirySource.PHONE,
                sales_api.InquirySource.WHATSAPP,
                sales_api.InquirySource.BOOKING_SITE,
                sales_api.InquirySource.MAIL,
                sales_api.InquirySource.SITE,
                sales_api.InquirySource.OTHER,
            )
        ],
        "clients": [{"value": str(c.id), "label": c.name} for c in clients],
        "selected_client": str(selected) if selected is not None else "",
        "open": selected is not None,
    }


async def clients_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    *,
    search: str,
    kind: str,
    remember: str | None = None,
) -> dict[str, Any]:
    """Вкладка «Клиенты»: поиск, вид, строки с числом запросов, «Добавить клиента». `remember` —
    «Что помнить» новой карточки из новости города: форма тогда открыта сразу."""
    clients = await sales_api.list_clients(actor)
    reads = await sales_api.list_inquiries(actor)
    names = await member_names(staff)
    base = base_path(staff)
    needle = search.casefold()
    counts: dict[uuid.UUID, int] = {}
    for read in reads:
        for client_id in {read.client_id, read.payer_client_id, read.recipient_client_id} - {None}:
            assert client_id is not None
            counts[client_id] = counts.get(client_id, 0) + 1
    shown = [
        client
        for client in clients
        if (not kind or client.kind.value == kind)
        and (not needle or needle in client.name.casefold() or needle in (client.bin_iin or ""))
    ]
    return {
        "search": search,
        "client_filters": [
            {
                "title": title,
                "current": value == kind,
                "href": base + "/clients" + (f"?kind={value}" if value else ""),
            }
            for value, title in CLIENT_FILTERS
        ],
        "kind_value": kind,
        "client_rows": [
            {
                "href": f"{base}/clients/{client.id}",
                "name": client.name,
                "kind": sales.CLIENT_KIND_LABELS[client.kind],
                "bin_iin": client.bin_iin or "",
                "manager": names.get(client.manager_user_id, "")
                if client.manager_user_id is not None
                else "",
                "inquiries": counts.get(client.id, 0),
            }
            for client in shown
        ],
        "new_client": {"remember": remember, "open": remember is not None},
        "client_kinds": client_kinds(),
        "segments": [{"value": i.key, "label": i.label} for i in config.sales.client_segments],
        "client_sources": [{"value": i.key, "label": i.label} for i in config.sales.client_sources],
        "empty": EMPTY_CLIENTS,
    }


def client_kinds() -> list[dict[str, str]]:
    return [{"value": k.value, "label": label} for k, label in sales.CLIENT_KIND_LABELS.items()]
