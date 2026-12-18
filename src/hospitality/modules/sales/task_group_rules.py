"""Задачи по срокам группы и листам без «Принято» (spec 0098 §6, §8, #1654); проход —
`task_rules.run_task_rules`.

- Срок группы — придержка, предоплата, список гостей, бесплатное уменьшение: задача менеджеру
  запроса с начала последнего рабочего дня перед сроком, надпись — с датой срока. Срок, уже
  прошедший к первому проходу, задачи не даёт: напоминать поздно. Ключ — правило, дата срока
  и запрос: срок поставили рукой или сменился заезд — прежняя задача уходит, новая встаёт
  к новой дате.
- Лист для служб, который какая-то служба не приняла, когда до заезда меньше
  `sheet_ack_hours`, — задача менеджеру, срок — начало этого окна. Ключ — id версии листа:
  новая версия — новый круг «Принято» и новая задача.

Задача уходит сама (закрыта без автора): запрос закрыт, проигран или передан, больше не
группа; у срока — дата срока другая; у листа — вышла новая версия, все службы приняли или
заезд наступил. Нет менеджера — задача руководителю отдела (`follow_assignees`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.group import deadlines, group_deadlines_due
from hospitality.modules.sales.group_models import SalesGroup, SalesSheet
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.service_sheets import arrival_moment, sheets_awaiting_ack
from hospitality.modules.sales.sheets import latest_sheet, sheet_read
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.modules.sales.task_models import SalesTask, TaskRule
from hospitality.modules.sales.task_schemas import DEADLINE_RULES, deadline_key, deadline_of
from hospitality.modules.sales.task_upkeep import RuleWant, rule_key, subject_of
from hospitality.modules.sales.working_time import working_day_before
from hospitality.platform.config import TenantConfig
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Сроки на неделю вперёд: последний рабочий день перед сроком попадает в сегодня при любых
# выходных отдела; лишнее отсекает проход («срок задачи — до конца сегодня»).
_LOOKAHEAD: Final = timedelta(days=7)
_KEY_OF_RULE: Final = {rule: key for key, rule in DEADLINE_RULES.items()}
GROUP_RULES: Final = frozenset({*DEADLINE_RULES.values(), TaskRule.SHEET_UNACKED})


async def group_wants(config: TenantConfig, now: datetime) -> list[RuleWant]:
    """Задачи по срокам открытых групп и листам без «Принято» — под `tenant_context`."""
    rules = config.sales
    today = now.astimezone(config.tzinfo).date()
    wants: list[RuleWant] = []
    for item in await group_deadlines_due(today + _LOOKAHEAD):
        if item.due < today:
            continue
        rule = DEADLINE_RULES[item.key]
        wants.append(
            RuleWant(
                rule,
                deadline_key(rule, item.due, item.inquiry_id),
                working_day_before(item.due, rules.working_hours, config.tzinfo),
                item.department,
                item.manager_user_id,
                item.inquiry_id,
            )
        )
    window = timedelta(hours=rules.sheet_ack_hours)
    for sheet in await sheets_awaiting_ack(now):
        wants.append(
            RuleWant(
                TaskRule.SHEET_UNACKED,
                rule_key(TaskRule.SHEET_UNACKED, sheet.sheet_id),
                (sheet.arrival_at - window).astimezone(UTC),
                sheet.department,
                sheet.manager_user_id,
                sheet.inquiry_id,
            )
        )
    return wants


async def resolve_group_gone(session: AsyncSession, config: TenantConfig, now: datetime) -> int:
    """Открытые задачи сроков группы и листов, чьё условие ушло, — закрыты без автора."""
    tasks = list(
        await session.scalars(
            select(SalesTask)
            .where(SalesTask.done_at.is_(None), SalesTask.rule.in_(GROUP_RULES))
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
        if (
            inquiry is None
            or inquiry.status in FINAL_STATUSES
            or inquiry.kind is not InquiryKind.GROUP
        ):
            gone = True
        elif task.rule is TaskRule.SHEET_UNACKED:
            gone = await _sheet_gone(session, task, config, now)
        else:
            gone = await _deadline_moved(session, task, inquiry, config)
        if gone:
            task.done_at = now
            resolved += 1
    if resolved:
        logger.info("sales.group_tasks_resolved", resolved=resolved)
    return resolved


async def _deadline_moved(
    session: AsyncSession, task: SalesTask, inquiry: SalesInquiry, config: TenantConfig
) -> bool:
    group = await session.scalar(select(SalesGroup).where(SalesGroup.inquiry_id == inquiry.id))
    key = _KEY_OF_RULE[task.rule]
    current = next(item.due for item in deadlines(inquiry, group, config.sales) if item.key is key)
    return current != deadline_of(task.rule, task.rule_key)


async def _sheet_gone(
    session: AsyncSession, task: SalesTask, config: TenantConfig, now: datetime
) -> bool:
    sheet = await session.get(SalesSheet, subject_of(task))
    if sheet is None or now >= arrival_moment(sheet, config):
        return True
    newest = await latest_sheet(session, sheet.inquiry_id)
    if newest is None or newest.id != sheet.id:
        return True
    return not (await sheet_read(session, sheet, 0)).pending_services
