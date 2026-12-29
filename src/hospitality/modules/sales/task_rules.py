"""Задачи по правилам отдела (spec 0098 §4, §8, #1514): проход воркера и подписчики событий.

Правила (сроки — по рабочему времени отдела, `working_time.py`; задача появляется в день срока;
в скобках — когда уходит сама):

- «Ответить клиенту» — менеджеру, `first_reply_minutes` рабочих от получения (первый ответ,
  запрос закрыт); запроса, который отдел нашёл сам (`OUTBOUND_SOURCES`), никто не ждёт;
- «Без ответственного» дольше той же нормы — руководителю отдела (назначен менеджер, ответили);
- «Клиент молчит» — менеджеру, начало `silence_days`-го рабочего дня после отправки версии
  (версия больше не «Отправлено»);
- «Срок предложения истёк» — менеджеру по событию `expired` (новая версия, запрос закрыт);
- «Договор клиента кончается» — ответственному клиента за `agreement_notice_days` до конца
  (договор дольше этого);
- «Закрыть расчёт» — менеджеру с начала рабочего дня выезда (шаг «Расчёт закрыт»);
- «Поступление» — менеджеру, без запроса — руководителю (распределено, «не наше», повтор);
- сроки группы и лист без «Принято» — менеджеру (`task_group_rules.py`, #1654).

Задача правила не хранит текста и носит `rule_key` «правило:id предмета» — UNIQUE в отеле:
повтор прохода и события второй задачи не ставит (P-8). Менеджер запроса сменился — задача
идёт новому; без менеджера и у ручной задачи того, кто больше не ведёт отдел, — руководителю.
Нет менеджера у задачи «менеджеру» — тоже руководителю. Без отдела задачи (поступление без
запроса) — руководителю любого отдела. Сбой отеля — ERROR ERR-SALES-037, остальные идут;
конец прохода — отметка возраста `sales_task_pass_age_seconds`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Final

import structlog
from sqlalchemy import and_, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.client_models import SalesAgreement, SalesClient
from hospitality.modules.sales.events import SalesQuoteStatusChanged, SalesReceiptRecorded
from hospitality.modules.sales.models import (
    OUTBOUND_SOURCES,
    InquiryStatus,
    SalesInquiry,
    SalesMilestone,
)
from hospitality.modules.sales.money_models import ReceiptDirection, SalesReceipt
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.steps import FINAL_STATUSES, STEPS_BY_KIND, MilestoneKey
from hospitality.modules.sales.task_group_rules import group_wants, resolve_group_gone
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.task_schemas import DEADLINE_RULES
from hospitality.modules.sales.task_upkeep import (
    HEAD_RECEIPT,
    RuleWant,
    follow_assignees,
    resolve_gone,
    rule_key,
)
from hospitality.modules.sales.working_time import (
    after_working_days,
    day_end,
    working_day_start,
    working_deadline,
)
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.platform.sales_access import SalesDepartment
from hospitality.platform.staff_sales_access import list_member_sales_access
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import mark_sales_task_pass
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

ERR_SALES_TASK_RULES_FAILED: Final = "ERR-SALES-037"

# Виды, у которых есть шаг «Расчёт закрыт» (§4): условия на период расчёта не закрывают.
_SETTLED_KINDS: Final = frozenset(
    k for k, steps in STEPS_BY_KIND.items() if MilestoneKey.SETTLED in steps
)
_HEAD_RECEIPT: Final = HEAD_RECEIPT


async def add_rule_task(session: AsyncSession, want: RuleWant) -> bool:
    """Поставить задачу правила, если её ещё нет: True — поставлена.

    Задача срока группы с тем же ключом, закрытая программой (без автора), открывается
    снова (#1666): срок сдвинули и вернули на прежнюю дату — условие вернулось, а второй
    задачи с той же датой ключ не даст. Закрытую человеком не трогаем.
    """
    statement = (
        insert(SalesTask)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            rule=want.rule,
            rule_key=want.key,
            department=want.department,
            inquiry_id=want.inquiry_id,
            client_id=want.client_id,
            assignee_user_id=want.assignee,
            due_at=want.due_at,
            created_at=utc_now(),
        )
        .on_conflict_do_update(
            constraint="uq_sales_tasks_rule_key",
            set_={"done_at": None},
            where=and_(
                SalesTask.rule.in_(DEADLINE_RULES.values()),
                SalesTask.done_at.is_not(None),
                SalesTask.done_by_user_id.is_(None),
            ),
        )
        .returning(SalesTask.id)
    )
    return (await session.scalar(statement)) is not None


# --- Подписчики событий (P-8: повтор доставки находит задачу по ключу) ---


async def task_on_quote_status(event: SalesQuoteStatusChanged) -> None:
    """Версия «Истекло» — «Срок предложения истёк» менеджеру запроса."""
    if event.to_status is not QuoteStatus.EXPIRED:
        return
    async with session_scope() as session:
        inquiry = await session.get(SalesInquiry, event.inquiry_id)
        if inquiry is None or inquiry.status in FINAL_STATUSES:
            return
        added = await add_rule_task(
            session,
            RuleWant(
                rule=TaskRule.QUOTE_EXPIRED,
                key=rule_key(TaskRule.QUOTE_EXPIRED, event.quote_id),
                due_at=utc_now(),
                department=inquiry.department,
                assignee=inquiry.manager_user_id,
                inquiry_id=inquiry.id,
            ),
        )
    logger.info("sales.task_rule_event", rule="quote_expired", added=added)


async def task_on_receipt(event: SalesReceiptRecorded) -> None:
    """Входящее поступление — менеджеру запроса «отнести к вехе» (записал он сам рукой — не
    нужно); без запроса — руководителю. По закрытому запросу — ещё и руководителю отдела."""
    if event.direction is not ReceiptDirection.IN:
        return
    now = utc_now()
    async with session_scope() as session:
        receipt = await session.get(SalesReceipt, event.receipt_id)
        if receipt is None:
            return
        inquiry = (
            await session.get(SalesInquiry, event.inquiry_id)
            if event.inquiry_id is not None
            else None
        )
        department = inquiry.department if inquiry is not None else None
        manager = inquiry.manager_user_id if inquiry is not None else None
        wants: list[RuleWant] = []
        if manager is None or manager != receipt.created_by_user_id:
            wants.append(
                RuleWant(
                    TaskRule.RECEIPT,
                    rule_key(TaskRule.RECEIPT, receipt.id),
                    now,
                    department,
                    manager,
                    inquiry.id if inquiry else None,
                )
            )
        if event.closed_inquiry and manager is not None:
            wants.append(
                RuleWant(
                    TaskRule.RECEIPT,
                    rule_key(_HEAD_RECEIPT, receipt.id),
                    now,
                    department,
                    None,
                    inquiry.id if inquiry else None,
                )
            )
        added = [await add_rule_task(session, want) for want in wants]
    logger.info("sales.task_rule_event", rule="receipt", added=sum(added))


# --- Проход воркера ---


async def run_task_rules() -> int:
    """Проход по отелям с включённым разделом: поставить задачи правил, снять ушедшие, отдать
    задачи новому ответственному. Вернуть число поставленных."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        added = 0
        for tenant_id in tenant_ids:
            try:
                with tenant_context(tenant_id):
                    added += await _pass_for_tenant()
            except Exception:
                logger.error(
                    "sales.task_pass_failed",
                    error_code=ERR_SALES_TASK_RULES_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
        mark_sales_task_pass()
        logger.info("sales.task_pass_finished", tenants=len(tenant_ids), added=added)
        return added


async def _pass_for_tenant() -> int:
    async with session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    if config is None or not config.sales_enabled:
        return 0
    now = utc_now()
    access = await list_member_sales_access(current_tenant_id())
    groups = await group_wants(config, now)
    async with session_scope() as session:
        wants = [
            *await _reply_wants(session, config, now),
            *await _silent_wants(session, config),
            *await _agreement_wants(session, config, now),
            *await _settlement_wants(session, config),
            *groups,
        ]
        until = day_end(now.astimezone(config.tzinfo).date(), config.tzinfo)
        added = 0
        for want in wants:
            if want.due_at < until:
                added += await add_rule_task(session, want)
    async with session_scope() as session:
        await resolve_gone(session, now)
        await resolve_group_gone(session, config, now)
        await follow_assignees(session, access)
    return added


async def _reply_wants(
    session: AsyncSession, config: TenantConfig, now: datetime
) -> list[RuleWant]:
    rules = config.sales
    rows = await session.execute(
        select(
            SalesInquiry.id,
            SalesInquiry.department,
            SalesInquiry.manager_user_id,
            SalesInquiry.received_at,
            SalesInquiry.source,
        ).where(SalesInquiry.status.not_in(FINAL_STATUSES), SalesInquiry.first_reply_at.is_(None))
    )
    wants: list[RuleWant] = []
    for inquiry_id, department, manager, received_at, source in rows:
        if manager is not None and source in OUTBOUND_SOURCES:
            continue
        due = working_deadline(
            received_at, rules.first_reply_minutes, rules.working_hours, config.tzinfo
        )
        if manager is not None:
            wants.append(
                RuleWant(
                    TaskRule.FIRST_REPLY,
                    rule_key(TaskRule.FIRST_REPLY, inquiry_id),
                    due,
                    department,
                    manager,
                    inquiry_id,
                )
            )
        elif due <= now:
            wants.append(
                RuleWant(
                    TaskRule.UNASSIGNED,
                    rule_key(TaskRule.UNASSIGNED, inquiry_id),
                    due,
                    department,
                    None,
                    inquiry_id,
                )
            )
    return wants


async def _silent_wants(session: AsyncSession, config: TenantConfig) -> list[RuleWant]:
    rules = config.sales
    rows = await session.execute(
        select(
            SalesQuote.id,
            SalesQuote.sent_at,
            SalesInquiry.id,
            SalesInquiry.department,
            SalesInquiry.manager_user_id,
        )
        .join(SalesInquiry, SalesInquiry.id == SalesQuote.inquiry_id)
        .where(SalesQuote.status == QuoteStatus.SENT, SalesInquiry.status.not_in(FINAL_STATUSES))
    )
    return [
        RuleWant(
            TaskRule.CLIENT_SILENT,
            rule_key(TaskRule.CLIENT_SILENT, quote_id),
            after_working_days(sent_at, rules.silence_days, rules.working_hours, config.tzinfo),
            department,
            manager,
            inquiry_id,
        )
        for quote_id, sent_at, inquiry_id, department, manager in rows
        if sent_at is not None
    ]


async def _agreement_wants(
    session: AsyncSession, config: TenantConfig, now: datetime
) -> list[RuleWant]:
    rules = config.sales
    today = now.astimezone(config.tzinfo).date()
    later = SalesAgreement.__table__.alias("later")
    rows = await session.execute(
        select(
            SalesAgreement.id, SalesAgreement.valid_to, SalesClient.id, SalesClient.manager_user_id
        )
        .join(SalesClient, SalesClient.id == SalesAgreement.client_id)
        .where(
            SalesAgreement.valid_to >= today,
            SalesAgreement.valid_to <= today + timedelta(days=rules.agreement_notice_days),
            SalesClient.anonymized_at.is_(None),
            ~exists().where(
                later.c.client_id == SalesAgreement.client_id,
                later.c.valid_to > SalesAgreement.valid_to,
            ),
        )
    )
    return [
        RuleWant(
            TaskRule.AGREEMENT_ENDING,
            rule_key(TaskRule.AGREEMENT_ENDING, agreement_id),
            working_day_start(
                valid_to - timedelta(days=rules.agreement_notice_days),
                rules.working_hours,
                config.tzinfo,
            ),
            SalesDepartment.ROOMS,
            manager,
            client_id=client_id,
        )
        for agreement_id, valid_to, client_id, manager in rows
    ]


async def _settlement_wants(session: AsyncSession, config: TenantConfig) -> list[RuleWant]:
    rules = config.sales
    settled = exists().where(
        SalesMilestone.inquiry_id == SalesInquiry.id, SalesMilestone.key == MilestoneKey.SETTLED
    )
    rows = await session.execute(
        select(
            SalesInquiry.id,
            SalesInquiry.department,
            SalesInquiry.manager_user_id,
            SalesInquiry.check_out,
        ).where(
            SalesInquiry.status == InquiryStatus.CONFIRMED,
            SalesInquiry.kind.in_(_SETTLED_KINDS),
            SalesInquiry.check_out.is_not(None),
            ~settled,
        )
    )
    return [
        RuleWant(
            TaskRule.CLOSE_SETTLEMENT,
            rule_key(TaskRule.CLOSE_SETTLEMENT, inquiry_id),
            working_day_start(check_out, rules.working_hours, config.tzinfo),
            department,
            manager,
            inquiry_id,
        )
        for inquiry_id, department, manager, check_out in rows
        if check_out is not None
    ]
