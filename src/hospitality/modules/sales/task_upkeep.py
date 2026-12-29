"""Уход за задачами правил (spec 0098 §8, #1514): снять ушедшие, отдать новому ответственному,
выбрать для пуша о сроке. Постановка — `task_rules.py`.

Пуш о сроке — один раз на задачу (`pushed_at`), когда срок наступил: исполнителю и тем, кто
сегодня его замещает (spec 0108 §4: дела и пуши идут заместителю); задача руководителю — всем
с `assign` в отделе. Срок прошёл больше суток назад (включили пуш, воркер стоял) — задача
отмечается без пуша: её видно в «Моих делах». Текст пуша — надпись правила и номер запроса,
без имён, текста задачи и сумм (канон `staff_push`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.client_models import SalesAgreement, SalesClient
from hospitality.modules.sales.models import (
    OUTBOUND_SOURCES,
    InquiryStatus,
    SalesInquiry,
    SalesMilestone,
    SalesSubstitution,
)
from hospitality.modules.sales.money_models import ReceiptState, SalesReceipt
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.receipt_match import returned_by_link
from hospitality.modules.sales.steps import FINAL_STATUSES, MilestoneKey
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.task_schemas import TaskPush, public_label
from hospitality.platform.config import load_tenant_config
from hospitality.platform.sales_access import SalesAccess, SalesDepartment, SalesPermission
from hospitality.platform.staff_sales_access import list_member_sales_access
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

HEAD_RECEIPT: Final = "receipt_head"
PUSH_TITLE: Final = "Продажи"
PUSH_WINDOW: Final = timedelta(days=1)
_PUSH_LIMIT: Final = 200
# Правила «менеджеру запроса»: задача идёт за менеджером при смене ответственного.
_MANAGER_RULES: Final = frozenset(
    {
        TaskRule.FIRST_REPLY,
        TaskRule.CLIENT_SILENT,
        TaskRule.QUOTE_EXPIRED,
        TaskRule.CLOSE_SETTLEMENT,
        TaskRule.GROUP_HOLD,
        TaskRule.GROUP_PREPAYMENT,
        TaskRule.GROUP_FINAL_LIST,
        TaskRule.GROUP_REDUCTION,
        TaskRule.SHEET_UNACKED,
    }
)


@dataclass(frozen=True)
class RuleWant:
    """Задача, которую правило хочет поставить: ставит `task_rules.add_rule_task`, если
    задачи с этим `key` в отеле ещё нет."""

    rule: TaskRule
    key: str
    due_at: datetime
    department: SalesDepartment | None
    assignee: uuid.UUID | None
    inquiry_id: uuid.UUID | None = None
    client_id: uuid.UUID | None = None


def rule_key(rule: TaskRule | str, subject_id: uuid.UUID) -> str:
    value = rule.value if isinstance(rule, TaskRule) else rule
    return f"{value}:{subject_id}"


def subject_of(task: SalesTask) -> uuid.UUID | None:
    """Предмет задачи правила — id после двоеточия в `rule_key`."""
    if task.rule_key is None:
        return None
    return uuid.UUID(task.rule_key.rpartition(":")[2])


def _works(access: Mapping[uuid.UUID, SalesAccess], user_id: uuid.UUID, task: SalesTask) -> bool:
    member = access.get(user_id)
    if member is None:
        return False
    if task.department is None:
        return any(member.can_edit(d) for d in SalesDepartment)
    return member.can_edit(task.department)


async def _gone(session: AsyncSession, task: SalesTask, inquiry: SalesInquiry | None) -> bool:
    """Условие правила ушло — задача закрывается сама."""
    subject = subject_of(task)
    final = inquiry is not None and inquiry.status in FINAL_STATUSES
    if task.rule in (TaskRule.FIRST_REPLY, TaskRule.UNASSIGNED):
        if inquiry is None or final or inquiry.first_reply_at is not None:
            return True
        if task.rule is TaskRule.FIRST_REPLY:
            # Тем же условием `task_rules._reply_wants` новую не ставит: отдел нашёл запрос сам.
            return inquiry.manager_user_id is not None and inquiry.source in OUTBOUND_SOURCES
        return inquiry.manager_user_id is not None
    if task.rule is TaskRule.CLIENT_SILENT:
        quote = await session.get(SalesQuote, subject)
        return final or quote is None or quote.status is not QuoteStatus.SENT
    if task.rule is TaskRule.QUOTE_EXPIRED:
        quote = await session.get(SalesQuote, subject)
        if final or quote is None:
            return True
        newest = await session.scalar(
            select(func.max(SalesQuote.version)).where(SalesQuote.inquiry_id == quote.inquiry_id)
        )
        return newest is not None and newest > quote.version
    if task.rule is TaskRule.CLOSE_SETTLEMENT:
        settled = await session.scalar(
            select(SalesMilestone.id).where(
                SalesMilestone.inquiry_id == task.inquiry_id,
                SalesMilestone.key == MilestoneKey.SETTLED,
            )
        )
        return (
            settled is not None
            or inquiry is None
            or inquiry.status in (InquiryStatus.CLOSED, InquiryStatus.LOST)
        )
    if task.rule is TaskRule.AGREEMENT_ENDING:
        agreement = await session.get(SalesAgreement, subject)
        if agreement is None:
            return True
        later = await session.scalar(
            select(SalesAgreement.id).where(
                SalesAgreement.client_id == agreement.client_id,
                SalesAgreement.valid_to > agreement.valid_to,
            )
        )
        client = await session.get(SalesClient, agreement.client_id)
        return later is not None or client is None or client.anonymized_at is not None
    if task.rule is TaskRule.RECEIPT:
        receipt = await session.get(SalesReceipt, subject)
        return (
            receipt is None
            or receipt.state is not ReceiptState.RECEIVED
            or receipt.allocated_amount >= receipt.amount
            or await returned_by_link(receipt)
        )
    return False


async def resolve_gone(session: AsyncSession, now: datetime) -> int:
    """Открытые задачи правил, чьё условие ушло, — закрыты без автора."""
    tasks = list(
        await session.scalars(
            select(SalesTask)
            .where(SalesTask.done_at.is_(None), SalesTask.rule != TaskRule.MANUAL)
            .with_for_update(skip_locked=True)
        )
    )
    resolved = 0
    for task in tasks:
        inquiry = (
            await session.get(SalesInquiry, task.inquiry_id)
            if task.inquiry_id is not None
            else None
        )
        if await _gone(session, task, inquiry):
            task.done_at = now
            resolved += 1
    if resolved:
        logger.info("sales.tasks_resolved", resolved=resolved)
    return resolved


async def follow_assignees(session: AsyncSession, access: Mapping[uuid.UUID, SalesAccess]) -> int:
    """Задача менеджеру — за нынешним менеджером запроса, «договор кончается» — за
    ответственным клиента; исполнитель больше не ведёт отдел — задача руководителю."""
    tasks = list(
        await session.scalars(
            select(SalesTask).where(SalesTask.done_at.is_(None)).with_for_update(skip_locked=True)
        )
    )
    moved = 0
    for task in tasks:
        wanted = task.assignee_user_id
        if task.rule in _MANAGER_RULES or (
            task.rule is TaskRule.RECEIPT
            and task.rule_key is not None
            and not task.rule_key.startswith(HEAD_RECEIPT)
            and task.inquiry_id is not None
        ):
            inquiry = await session.get(SalesInquiry, task.inquiry_id)
            wanted = inquiry.manager_user_id if inquiry is not None else None
        elif task.rule is TaskRule.AGREEMENT_ENDING and task.client_id is not None:
            client = await session.get(SalesClient, task.client_id)
            wanted = client.manager_user_id if client is not None else None
        if wanted is not None and not _works(access, wanted, task):
            wanted = None
        if wanted != task.assignee_user_id:
            task.assignee_user_id = wanted
            moved += 1
    if moved:
        logger.info("sales.tasks_reassigned", moved=moved)
    return moved


def push_body(task: SalesTask, number: int | None) -> str:
    """«Срок: Ответить клиенту · П-12» — без имён, текста задачи и сумм."""
    label = public_label(task.rule, task.rule_key)
    return f"Срок: {label}" + (f" · П-{number}" if number is not None else "")


async def _deputies(
    session: AsyncSession, absent: uuid.UUID, department: SalesDepartment | None, today: date
) -> set[uuid.UUID]:
    query = select(SalesSubstitution.deputy_user_id, SalesSubstitution.permissions).where(
        SalesSubstitution.absent_user_id == absent,
        SalesSubstitution.ended_at.is_(None),
        SalesSubstitution.starts_on <= today,
        SalesSubstitution.ends_on >= today,
    )
    if department is not None:
        query = query.where(SalesSubstitution.department == department)
    return {
        deputy
        for deputy, permissions in await session.execute(query)
        if SalesPermission.WORK.value in permissions
    }


def _heads(
    access: Mapping[uuid.UUID, SalesAccess], department: SalesDepartment | None
) -> set[uuid.UUID]:
    departments = [department] if department is not None else list(SalesDepartment)
    return {
        user_id
        for user_id, member in access.items()
        if any(member.has(SalesPermission.ASSIGN, d) for d in departments)
    }


async def tasks_to_push() -> list[TaskPush]:
    """Задачи отеля, чей срок наступил и о которых ещё не звали; давние — отметить без пуша.
    Работает под `tenant_context` вызывающего; раздел выключен или конфиг отеля не читается
    (онбординг не закончен) — пусто: проход рассылки зовёт это для каждого отеля."""
    try:
        async with session_scope() as session:
            config = await load_tenant_config(session, current_tenant_id())
    except AppError:
        return []
    if not config.sales_enabled:
        return []
    now = utc_now()
    today = now.astimezone(config.tzinfo).date()
    access = await list_member_sales_access(current_tenant_id())
    pushes: list[TaskPush] = []
    async with session_scope() as session:
        await session.execute(
            update(SalesTask)
            .where(
                SalesTask.done_at.is_(None),
                SalesTask.pushed_at.is_(None),
                SalesTask.due_at < now - PUSH_WINDOW,
            )
            .values(pushed_at=now)
        )
        rows = (
            await session.execute(
                select(SalesTask, SalesInquiry.number)
                .outerjoin(SalesInquiry, SalesInquiry.id == SalesTask.inquiry_id)
                .where(
                    SalesTask.done_at.is_(None),
                    SalesTask.pushed_at.is_(None),
                    SalesTask.due_at <= now,
                )
                .order_by(SalesTask.due_at)
                .limit(_PUSH_LIMIT)
            )
        ).all()
        for task, number in rows:
            if task.assignee_user_id is None:
                users = _heads(access, task.department)
            else:
                users = {task.assignee_user_id} | await _deputies(
                    session, task.assignee_user_id, task.department, today
                )
            pushes.append(
                TaskPush(task_id=task.id, user_ids=frozenset(users), body=push_body(task, number))
            )
    return pushes


async def mark_tasks_pushed(task_ids: list[uuid.UUID]) -> None:
    """Пуш о сроке ушёл (или звать некого) — второй раз не зовём."""
    if not task_ids:
        return
    async with session_scope() as session:
        await session.execute(
            update(SalesTask)
            .where(SalesTask.id.in_(task_ids), SalesTask.pushed_at.is_(None))
            .values(pushed_at=utc_now())
        )
