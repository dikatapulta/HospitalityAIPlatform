"""Обзор отдела за месяц (spec 0098 §8, #1514).

Открывается четырьмя вопросами руководителя: что в работе (открытые по статусам); кому не
ответили («Без ответственного» и ждут первого ответа дольше нормы); какие деньги ожидаются (вехи
месяца) и просрочены (задолженность); что может сорваться — сроки групп отдела на `RISK_DAYS`
вперёд, кроме тех, чья задача уже закрыта, и просроченные дела отдела (среди них — листы без
«Принято», #1654). Ниже —
четыре показателя денег (`overview_money.py`) и доля плана от «Подтверждено», нерабочее время,
источники и доля дошедших, сотрудники, сегменты, причины отказа, «Не смогли продать».

Обзор с суммами — `finance` в отделе (spec 0108 §3); показатели сотрудников — данные работника:
только руководителю (`assign`). «Оказано» — None: «Итог группы» при закрытии расчёта ещё не
вводится. Ключи разбивок — значения перечислений и списков отеля; надписи — кабинет.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import forbidden, hotel_today, not_found, sales_config
from hospitality.modules.sales.client_models import SalesClient
from hospitality.modules.sales.group import group_deadlines_due
from hospitality.modules.sales.group_schemas import GroupDeadlineDue
from hospitality.modules.sales.models import OUTBOUND_SOURCES, InquiryStatus, SalesInquiry
from hospitality.modules.sales.overview_money import (
    confirmed_by_inquiry,
    in_work_amount,
    latest_totals,
    money_due,
    received_amount,
)
from hospitality.modules.sales.overview_schemas import (
    Bucket,
    LostSale,
    Overview,
    OverviewInquiry,
    StaffRow,
)
from hospitality.modules.sales.quote_models import QuoteStatus
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.modules.sales.targets import month_targets
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.task_schemas import DEADLINE_RULES, deadline_key
from hospitality.modules.sales.working_time import is_off_hours, working_seconds
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.sales_config import LOST_REASON_DUPLICATE
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_ZERO: Final = Decimal(0)
REACHED: Final = frozenset({InquiryStatus.CONFIRMED, InquiryStatus.CLOSED})
# «Не смогли продать» (§8): нет номеров на даты, зал занят.
CANNOT_SELL_REASONS: Final = frozenset({"no_rooms", "hall_busy"})
# «Что может сорваться»: сроки групп от сегодня на столько дней вперёд.
RISK_DAYS: Final = 7


def _next_month(first: date) -> date:
    return date(first.year + first.month // 12, first.month % 12 + 1, 1)


def _value(item: object) -> str | None:
    if item is None:
        return None
    return item.value if isinstance(item, StrEnum) else str(item)


def _buckets(
    rows: Iterable[SalesInquiry],
    key_of: Callable[[SalesInquiry], object],
    amounts: dict[uuid.UUID, Decimal] | None = None,
) -> list[Bucket]:
    counts: Counter[str | None] = Counter()
    reached: Counter[str | None] = Counter()
    money: defaultdict[str | None, Decimal] = defaultdict(lambda: _ZERO)
    for row in rows:
        name = _value(key_of(row))
        counts[name] += 1
        reached[name] += row.status in REACHED
        money[name] += (amounts or {}).get(row.id, _ZERO)
    return [
        Bucket(key=name, count=count, reached=reached[name], amount=money[name])
        for name, count in counts.most_common()
    ]


@dataclass(frozen=True)
class _Rows:
    """Запросы отдела для обзора: открытые сейчас, пришедшие в месяце, отказы месяца."""

    open: list[SalesInquiry]
    month: list[SalesInquiry]
    lost: list[SalesInquiry]


async def _load(
    session: AsyncSession, department: SalesDepartment, start: datetime, end: datetime
) -> _Rows:
    in_department = SalesInquiry.department == department
    # «Дубль» — второй запрос той же продажи (§7): ни в запросах месяца, ни в отказах его нет.
    not_duplicate = or_(
        SalesInquiry.lost_reason.is_(None), SalesInquiry.lost_reason != LOST_REASON_DUPLICATE
    )
    return _Rows(
        open=list(
            await session.scalars(
                select(SalesInquiry).where(
                    in_department, SalesInquiry.status.not_in(FINAL_STATUSES)
                )
            )
        ),
        month=list(
            await session.scalars(
                select(SalesInquiry)
                .where(
                    in_department,
                    not_duplicate,
                    SalesInquiry.received_at >= start,
                    SalesInquiry.received_at < end,
                )
                .order_by(SalesInquiry.number)
            )
        ),
        lost=list(
            await session.scalars(
                select(SalesInquiry)
                .where(
                    in_department,
                    not_duplicate,
                    SalesInquiry.status == InquiryStatus.LOST,
                    SalesInquiry.closed_at >= start,
                    SalesInquiry.closed_at < end,
                )
                .order_by(SalesInquiry.number)
            )
        ),
    )


async def _segments(session: AsyncSession, rows: list[SalesInquiry]) -> dict[uuid.UUID, str | None]:
    clients = {row.client_id for row in rows if row.client_id is not None}
    if not clients:
        return {}
    pairs = await session.execute(
        select(SalesClient.id, SalesClient.segment_key).where(SalesClient.id.in_(clients))
    )
    return {client_id: segment for client_id, segment in pairs}


async def department_overview(
    actor: SalesActor, department: SalesDepartment, month: date
) -> Overview:
    """Обзор отдела за месяц: `finance` в отделе; чужой отдел — 001, без `finance` — 006."""
    config = await sales_config(actor)
    if not actor.can_view(department):
        raise not_found("Sales department")
    if not actor.can(SalesPermission.FINANCE, department):
        raise forbidden("Sales access does not allow finance")
    rules, zone = config.sales, config.tzinfo
    hours, norm = rules.working_hours, rules.first_reply_minutes * 60
    first = month.replace(day=1)
    following = _next_month(first)
    start = datetime.combine(first, time(0), tzinfo=zone)
    end = datetime.combine(following, time(0), tzinfo=zone)
    now, today = utc_now(), hotel_today(config)
    ahead = [
        item
        for item in await group_deadlines_due(today + timedelta(days=RISK_DAYS))
        if item.department is department and item.due >= today
    ]
    async with session_scope() as session:
        rows = await _load(session, department, start, end)
        latest = await latest_totals(session, [r.id for r in (*rows.open, *rows.month, *rows.lost)])
        confirmed = await confirmed_by_inquiry(session, department, first, rules.plan_basis, zone)
        segments = await _segments(session, rows.month)
        expected, expected_count, overdue, overdue_count = await money_due(
            session, department, first, following, today
        )
        overdue_tasks = await _overdue_tasks(session, department, now)
        group_deadlines = await _deadlines_ahead(session, ahead)
        received = await received_amount(session, department, start, end)
        targets = await month_targets(session, department, first)
    amounts = {inquiry_id: amount for inquiry_id, (_, amount) in confirmed.items()}
    staff = None
    if actor.can(SalesPermission.ASSIGN, department):
        staff = [
            row.model_copy(update={"plan": targets.get(row.user_id)})
            for row in _staff(rows.month, confirmed, config)
        ]
    logger.info(
        "sales.overview_viewed",
        department=department.value,
        month=first.isoformat(),
        actor_user_id=str(actor.user_id),
    )
    return Overview(
        department=department,
        month=first,
        open_by_status=_buckets(rows.open, lambda r: r.status),
        unassigned=sum(r.manager_user_id is None for r in rows.open),
        over_norm=sum(
            working_seconds(r.received_at, now, hours, zone) > norm
            for r in rows.open
            if r.first_reply_at is None and r.source not in OUTBOUND_SOURCES
        ),
        expected=expected,
        expected_count=expected_count,
        overdue=overdue,
        overdue_count=overdue_count,
        overdue_tasks=overdue_tasks,
        group_deadlines=group_deadlines,
        in_work=in_work_amount([r.id for r in rows.open], latest),
        confirmed=sum(amounts.values(), _ZERO),
        delivered=None,
        received=received,
        plan=sum(targets.values(), _ZERO) if targets else None,
        received_inquiries=len(rows.month),
        off_hours=sum(is_off_hours(r.received_at, hours, zone) for r in rows.month),
        sources=_buckets(rows.month, lambda r: r.source),
        segments=_buckets(
            rows.month, lambda r: segments.get(r.client_id) if r.client_id else None, amounts
        ),
        lost_reasons=_buckets(rows.lost, lambda r: r.lost_reason),
        cannot_sell=[
            LostSale(
                inquiry_id=r.id,
                number=r.number,
                reason=r.lost_reason or "",
                amount=latest[r.id][0] if r.id in latest else None,
            )
            for r in rows.lost
            if r.lost_reason in CANNOT_SELL_REASONS
        ],
        staff=staff,
        inquiries=[_inquiry(r, latest, config) for r in rows.month],
    )


def _inquiry(
    row: SalesInquiry, latest: dict[uuid.UUID, tuple[Decimal, QuoteStatus]], config: TenantConfig
) -> OverviewInquiry:
    return OverviewInquiry(
        id=row.id,
        number=row.number,
        received_at=row.received_at,
        off_hours=is_off_hours(row.received_at, config.sales.working_hours, config.tzinfo),
        source=row.source,
        kind=row.kind,
        status=row.status,
        manager_user_id=row.manager_user_id,
        rooms_count=row.rooms_count,
        check_in=row.check_in,
        check_out=row.check_out,
        amount=latest[row.id][0] if row.id in latest else None,
    )


def _staff(
    month_rows: list[SalesInquiry],
    confirmed: dict[uuid.UUID, tuple[uuid.UUID | None, Decimal]],
    config: TenantConfig,
) -> list[StaffRow]:
    """Сотрудники: запросы месяца, дошедшие, «Подтверждено» месяца, среднее время ответа."""
    hours, zone = config.sales.working_hours, config.tzinfo
    received: Counter[uuid.UUID] = Counter()
    reached: Counter[uuid.UUID] = Counter()
    replies: defaultdict[uuid.UUID, list[int]] = defaultdict(list)
    for row in month_rows:
        if row.manager_user_id is None:
            continue
        received[row.manager_user_id] += 1
        reached[row.manager_user_id] += row.status in REACHED
        if row.first_reply_at is not None and row.source not in OUTBOUND_SOURCES:
            replies[row.manager_user_id].append(
                working_seconds(row.received_at, row.first_reply_at, hours, zone)
            )
    money: defaultdict[uuid.UUID, Decimal] = defaultdict(lambda: _ZERO)
    for manager, amount in confirmed.values():
        if manager is not None:
            money[manager] += amount
    users = sorted(set(received) | set(money), key=lambda user: (-money[user], str(user)))
    return [
        StaffRow(
            user_id=user,
            received=received[user],
            reached=reached[user],
            confirmed=money[user],
            plan=None,
            first_reply_seconds=sum(replies[user]) // len(replies[user]) if replies[user] else None,
        )
        for user in users
    ]


async def _overdue_tasks(
    session: AsyncSession, department: SalesDepartment, now: datetime
) -> list[Bucket]:
    rows = await session.scalars(
        select(SalesTask.rule).where(
            SalesTask.department == department,
            SalesTask.done_at.is_(None),
            SalesTask.due_at < now,
        )
    )
    counts = Counter(rule.value for rule in rows)
    return [Bucket(key=rule, count=count) for rule, count in counts.most_common()]


async def _deadlines_ahead(session: AsyncSession, items: list[GroupDeadlineDue]) -> list[Bucket]:
    """Сроки групп по видам (ключ — правило задачи срока); срок, чья задача уже закрыта, —
    сделан и не считается."""
    keys = {
        deadline_key(DEADLINE_RULES[item.key], item.due, item.inquiry_id): DEADLINE_RULES[item.key]
        for item in items
    }
    if not keys:
        return []
    done = set(
        await session.scalars(
            select(SalesTask.rule_key).where(
                SalesTask.rule_key.in_(keys), SalesTask.done_at.is_not(None)
            )
        )
    )
    counts = Counter(rule for key, rule in keys.items() if key not in done)
    return [
        Bucket(key=rule.value, count=counts[rule])
        for rule in DEADLINE_RULES.values()
        if counts[rule]
    ]
