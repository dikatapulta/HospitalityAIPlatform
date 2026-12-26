"""Вкладка «Обзор» «Продаж» (spec 0098 §8, #1514): обзор отдела за месяц и «План на месяц».

Сверху — четыре вопроса руководителя, ниже — четыре показателя денег раздельно (ни один не
выдаётся за другой), доля плана от «Подтверждено», нерабочее время, источники и доля дошедших,
сотрудники (только руководителю), сегменты, причины отказа, «Не смогли продать». «Скачать Excel» —
CSV, который Excel открывает двойным щелчком (канон `memos_archive_file.csv_bytes`), файл не
хранится, выгрузка — строка журнала (`finance`). Данные — `modules/sales/api.py`; тексты —
запись founder-review PR этой задачи. Блок «Отель и рынок» и «Загрузить отчёт о рынке» —
`sales_market_view.py` (spec 0100 §8), выручка номеров по Opera — `sales_pms_view.py` (§2).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.humanize import duration_label_ru
from hospitality.staff_portal import memos_archive_file, memos_texts, sales
from hospitality.staff_portal.sales_market_view import market_block, market_form
from hospitality.staff_portal.sales_pms_view import production_section
from hospitality.staff_portal.sales_views import base_path, day, hotel_today, money

Q_IN_WORK: Final = "Что в работе"
Q_NOT_ANSWERED: Final = "Кому не ответили"
Q_MONEY: Final = "Какие деньги ожидаются и просрочены"
Q_RISK: Final = "Что может сорваться"
UNASSIGNED: Final = "Без ответственного: {n}"
OVER_NORM: Final = "Ждут первого ответа дольше нормы: {n}"
EXPECTED: Final = "Ожидается до конца месяца: {amount} · вех оплаты: {n}"
OVERDUE: Final = "Задолженность: {amount} · вех оплаты: {n}"
NO_OPEN: Final = "Открытых запросов нет."
DEADLINES_AHEAD: Final = "{label} — в ближайшие {days} дней: {n}"
NO_RISK: Final = "Сроков групп в ближайшие {days} дней и просроченных дел нет."
IN_WORK_HINT: Final = "последняя версия предложения, ещё не принятая клиентом"
CONFIRMED_HINTS: Final = {
    "stay": "принятые клиентом версии — по ночам и дню мероприятия месяца",
    "accepted": "принятые клиентом версии — по дню, когда клиент принял",
}
DELIVERED_NONE: Final = "нет данных: появится с «Итогом группы» при закрытии расчёта"
RECEIVED_HINT: Final = "подтверждённые оплаты минус возвраты"
PLAN: Final = "План: {plan} · выполнено {share} %"
NO_PLAN: Final = "План на месяц не задан"
OFF_HOURS: Final = "Пришли в нерабочее время: {n} из {total}"
NOT_SET: Final = "Не указан"
DOWNLOAD: Final = "Скачать Excel"
CSV_NAME: Final = "obzor-{department}-{month}.csv"


def finance_departments(actor: sales_api.SalesActor) -> list[sales_api.SalesDepartment]:
    """Отделы «Обзора»: деньги отдела с суммами — `finance` (spec 0108 §3)."""
    return [
        d
        for d in sales_api.SalesDepartment
        if actor.can_view(d) and actor.can(sales_api.SalesPermission.FINANCE, d)
    ]


def parse_month(value: str | None, config: TenantConfig) -> date:
    """`?month=2026-12` → 1 декабря 2026; пусто или чужое — текущий месяц отеля."""
    try:
        return date.fromisoformat(f"{value}-01") if value else hotel_today(config).replace(day=1)
    except ValueError:
        return hotel_today(config).replace(day=1)


def _shift(month: date, months: int) -> date:
    index = month.year * 12 + month.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _share(part: int | Decimal, whole: int | Decimal) -> str:
    return f"{round(Decimal(part) * 100 / Decimal(whole))}" if whole else "—"


def _labels(config: TenantConfig) -> dict[str, dict[str | None, str]]:
    rules = config.sales
    return {
        "status": {s.value: label for s, label in sales.STATUS_LABELS.items()},
        "source": {s.value: label for s, label in sales.SOURCE_LABELS.items()},
        "segment": {item.key: item.label for item in rules.client_segments},
        "reason": {item.key: item.label for item in rules.lost_reasons},
        "rule": {r.value: label for r, label in sales_api.RULE_LABELS.items()},
    }


def _rows(
    buckets: Sequence[sales_api.Bucket], labels: dict[str | None, str], *, amounts: bool = False
) -> list[dict[str, str]]:
    return [
        {
            "label": labels.get(b.key, b.key or NOT_SET),
            "count": str(b.count),
            "reached": str(b.reached),
            "share": _share(b.reached, b.count),
            "amount": money(b.amount) if amounts else "",
        }
        for b in buckets
    ]


async def overview_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    department: sales_api.SalesDepartment,
    month: date,
) -> dict[str, Any]:
    data = await sales_api.department_overview(actor, department, month)
    members = await list_tenant_members(staff.tenant_id)
    names = {m.user_id: m.display_name for m in members}
    labels = _labels(config)
    base = base_path(staff)
    query = f"department={department.value}"
    plan = (
        PLAN.format(plan=money(data.plan), share=_share(data.confirmed, data.plan))
        if data.plan
        else NO_PLAN
    )
    return {
        "overview": {
            "month_title": memos_texts.month_text(data.month),
            "previous": f"{base}/overview?{query}&month={_shift(data.month, -1):%Y-%m}",
            "next": f"{base}/overview?{query}&month={_shift(data.month, 1):%Y-%m}",
            "departments": [
                {
                    "label": sales.DEPARTMENT_LABELS[d],
                    "href": f"{base}/overview?department={d.value}&month={data.month:%Y-%m}",
                    "current": d is department,
                }
                for d in finance_departments(actor)
            ],
            "download": f"{base}/overview.csv?{query}&month={data.month:%Y-%m}",
            "download_label": DOWNLOAD,
            "questions": _questions(data, labels),
            "indicators": [
                {"title": "В работе", "value": money(data.in_work), "hint": IN_WORK_HINT},
                {
                    "title": "Подтверждено",
                    "value": money(data.confirmed),
                    "hint": CONFIRMED_HINTS[config.sales.plan_basis],
                },
                {"title": "Оказано", "value": "—", "hint": DELIVERED_NONE},
                {"title": "Получено", "value": money(data.received), "hint": RECEIVED_HINT},
            ],
            "plan": plan,
            "off_hours": OFF_HOURS.format(n=data.off_hours, total=data.received_inquiries),
            "sources": _rows(data.sources, labels["source"]),
            "segments": _rows(data.segments, labels["segment"], amounts=True),
            "lost_reasons": _rows(data.lost_reasons, labels["reason"]),
            "cannot_sell": [
                {
                    "label": f"П-{s.number}",
                    "href": f"{base}/inquiries/{s.inquiry_id}",
                    "reason": labels["reason"].get(s.reason, s.reason),
                    "amount": money(s.amount),
                }
                for s in data.cannot_sell
            ],
            "staff": _staff(data.staff, names),
        },
        "plan_form": _plan_form(actor, members, department, data.month),
        "market": market_block(
            await sales_api.month_market_report(actor, department, data.month), config.tzinfo
        ),
        "market_form": market_form(actor, department),
        "production": production_section(
            await sales_api.month_production(actor, department, data.month), data, config
        ),
    }


def _questions(data: sales_api.Overview, labels: dict[str, dict[str | None, str]]) -> list[Any]:
    in_work = [f"{labels['status'].get(b.key, b.key)}: {b.count}" for b in data.open_by_status]
    days = sales_api.RISK_DAYS
    ahead = [
        DEADLINES_AHEAD.format(label=labels["rule"].get(b.key, b.key), days=days, n=b.count)
        for b in data.group_deadlines
    ]
    overdue = [f"{labels['rule'].get(b.key, b.key)}: {b.count}" for b in data.overdue_tasks]
    risks = ahead + overdue
    return [
        {"title": Q_IN_WORK, "lines": in_work or [NO_OPEN]},
        {
            "title": Q_NOT_ANSWERED,
            "lines": [
                UNASSIGNED.format(n=data.unassigned),
                OVER_NORM.format(n=data.over_norm),
            ],
        },
        {
            "title": Q_MONEY,
            "lines": [
                EXPECTED.format(amount=money(data.expected), n=data.expected_count),
                OVERDUE.format(amount=money(data.overdue), n=data.overdue_count),
            ],
        },
        {"title": Q_RISK, "lines": risks or [NO_RISK.format(days=days)]},
    ]


def _staff(
    rows: list[sales_api.StaffRow] | None, names: dict[uuid.UUID, str]
) -> list[dict[str, str]] | None:
    if rows is None:
        return None
    return [
        {
            "name": names.get(r.user_id, "Сотрудник"),
            "received": str(r.received),
            "reached": str(r.reached),
            "confirmed": money(r.confirmed),
            "plan": money(r.plan) if r.plan is not None else "—",
            "share": _share(r.confirmed, r.plan) if r.plan else "—",
            "reply": duration_label_ru(max(r.first_reply_seconds, 60))
            if r.first_reply_seconds is not None
            else "—",
        }
        for r in rows
    ]


def _plan_form(
    actor: sales_api.SalesActor,
    members: list[Any],
    department: sales_api.SalesDepartment,
    month: date,
) -> dict[str, Any] | None:
    """«План на месяц» — у кого `settings` в отделе; кому — сотрудники, ведущие отдел."""
    if not actor.can(sales_api.SalesPermission.SETTINGS, department):
        return None
    return {
        "department": department.value,
        "month": month.isoformat(),
        "members": [
            {"value": str(m.user_id), "label": m.display_name}
            for m in members
            if m.sales_access.can_edit(department)
        ],
    }


def _number(value: Decimal | None) -> str:
    """Сумма числом с запятой — Excel в русской локали складывает её (как `billing/export`)."""
    return "" if value is None else format(value, "f").replace(".", ",")


def overview_csv(
    data: sales_api.Overview, config: TenantConfig, names: dict[uuid.UUID, str]
) -> bytes:
    """Файл «Скачать Excel»: показатели обзора, затем список запросов месяца."""
    labels = _labels(config)
    summary: list[Sequence[str]] = [
        ("В работе", _number(data.in_work)),
        ("Подтверждено", _number(data.confirmed)),
        ("Оказано", DELIVERED_NONE),
        ("Получено", _number(data.received)),
        ("План", _number(data.plan) if data.plan else NO_PLAN),
        ("Запросов за месяц", str(data.received_inquiries)),
        ("Пришли в нерабочее время", str(data.off_hours)),
        ("Без ответственного", str(data.unassigned)),
        ("Ждут первого ответа дольше нормы", str(data.over_norm)),
        ("Задолженность", _number(data.overdue)),
        ("", ""),
    ]
    header = (
        "Запрос",
        "Получен",
        "Нерабочее время",
        "Источник",
        "Вид",
        "Статус",
        "Менеджер",
        "Номеров",
        "Заезд",
        "Выезд",
        "Сумма последней версии",
    )
    inquiries = [
        (
            f"П-{i.number}",
            day(i.received_at.astimezone(config.tzinfo).date()),
            "да" if i.off_hours else "",
            labels["source"].get(i.source.value, i.source.value),
            sales.KIND_LABELS[i.kind],
            labels["status"].get(i.status.value, i.status.value),
            names.get(i.manager_user_id, "") if i.manager_user_id else "",
            str(i.rooms_count or ""),
            day(i.check_in) if i.check_in else "",
            day(i.check_out) if i.check_out else "",
            _number(i.amount),
        )
        for i in data.inquiries
    ]
    title = (
        f"Обзор: {sales.DEPARTMENT_LABELS[data.department]}",
        memos_texts.month_text(data.month),
    )
    return memos_archive_file.csv_bytes(title, [*summary, header, *inquiries])
