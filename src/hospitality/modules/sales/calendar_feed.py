"""Личная ссылка на ленту календаря и сама лента (spec 0100 §9, #1526).

«Подписаться на календарь» выдаёт сотруднику с отметкой раздела ссылку для Outlook, Google
и телефона: токен — 32 случайных байта (`secrets.token_urlsafe`), в базе — SHA-256, сам токен
видит только ответ на нажатие. Нажал снова — новая ссылка, прежняя гаснет; «Отозвать ссылку»
удаляет строку. Ленту читают без входа, поэтому она жива, пока жив её хозяин: нет действующего
членства, отметки раздела или раздел у отеля выключен — `None`, как у неизвестной ссылки
(маршрут ответит 404).

В ленте — только сроки запросов сотрудника: его открытые задачи по запросам и сроки его
открытых групп днём. Задач по срокам группы нет — сам срок уже в ленте. Надпись — как у пуша
(`public_label`): надпись правила или «Дело» и «П-{n}»; текста задачи, имён, клиентов и сумм
нет — ленту читают серверы календаря за границей. Мероприятий залов нет (слово основателя
23.12, #1526). Задача замещаемого не попадает: лента — личная.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import date, datetime
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.sales.access import ERR_SALES_NOT_FOUND, load_config, sales_config
from hospitality.modules.sales.calendar_ics import CalendarEvent, render_calendar
from hospitality.modules.sales.calendar_models import SalesCalendarToken
from hospitality.modules.sales.group import group_deadlines_due
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.task_models import SalesTask
from hospitality.modules.sales.task_schemas import DEADLINE_RULES, RULE_LABELS, public_label
from hospitality.platform.config import TENANT_NOT_CONFIGURED_ERROR_CODE
from hospitality.platform.sales_access import SalesAccess
from hospitality.platform.staff_sales_access import load_member_sales_access
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

CALENDAR_NAME: Final = "Сроки продаж"
# Токен в адресе — 43 знака base64url; длиннее — не наш, базу не спрашиваем.
MAX_TOKEN_LENGTH: Final = 64
# Сколько задач в ленте: у менеджера их десятки; предел держит размер ответа.
FEED_TASK_LIMIT: Final = 500
_TOKEN_BYTES: Final = 32


def hash_calendar_token(token: str) -> str:
    """SHA-256 токена — то, что лежит в базе и в ключе предела частоты."""
    return hashlib.sha256(token.encode()).hexdigest()


async def subscribe_calendar(actor: SalesActor) -> str:
    """Новая ссылка сотрудника — токен для адреса ленты; прежняя гаснет в той же записи."""
    await sales_config(actor)
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    async with session_scope() as session:
        statement = insert(SalesCalendarToken).values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            user_id=actor.user_id,
            token_hash=hash_calendar_token(token),
            created_at=utc_now(),
        )
        await session.execute(
            statement.on_conflict_do_update(
                constraint="uq_sales_calendar_tokens_user",
                set_={
                    "token_hash": statement.excluded.token_hash,
                    "created_at": statement.excluded.created_at,
                },
            )
        )
    logger.info("sales.calendar_subscribed", actor_user_id=str(actor.user_id))
    return token


async def revoke_calendar(actor: SalesActor) -> None:
    """«Отозвать ссылку»: лента сотрудника перестаёт открываться; ссылки нет — ничего."""
    await sales_config(actor)
    async with session_scope() as session:
        result = await session.execute(
            delete(SalesCalendarToken)
            .where(SalesCalendarToken.user_id == actor.user_id)
            .returning(SalesCalendarToken.id)
        )
        revoked = result.first() is not None
    logger.info("sales.calendar_revoked", actor_user_id=str(actor.user_id), revoked=revoked)


async def calendar_issued_at(actor: SalesActor) -> datetime | None:
    """Когда выдана действующая ссылка сотрудника; нет ссылки — None."""
    await sales_config(actor)
    async with session_scope() as session:
        return await session.scalar(
            select(SalesCalendarToken.created_at).where(SalesCalendarToken.user_id == actor.user_id)
        )


async def calendar_feed(token: str) -> str | None:
    """Текст ленты по токену из адреса; None — ссылки нет (неизвестна, отозвана, заменена,
    хозяин ушёл или без отметки, раздел выключен). Под `tenant_context` отеля из адреса:
    токен другого отеля RLS не покажет."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return None
    async with session_scope() as session:
        user_id = await session.scalar(
            select(SalesCalendarToken.user_id).where(
                SalesCalendarToken.token_hash == hash_calendar_token(token)
            )
        )
    if user_id is None:
        return None
    try:
        await load_config()
    except AppError as error:
        if error.code not in {ERR_SALES_NOT_FOUND, TENANT_NOT_CONFIGURED_ERROR_CODE}:
            raise
        return None
    access = await load_member_sales_access(user_id, current_tenant_id())
    if access is None or not access.has_any:
        return None
    events = [*await _task_events(user_id, access), *await _deadline_events(user_id, access)]
    logger.info("sales.calendar_read", user_id=str(user_id), events=len(events))
    return render_calendar(events, name=CALENDAR_NAME, stamp=utc_now())


async def _task_events(user_id: uuid.UUID, access: SalesAccess) -> list[CalendarEvent]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(SalesTask, SalesInquiry.number, SalesInquiry.department)
                .join(SalesInquiry, SalesInquiry.id == SalesTask.inquiry_id)
                .where(
                    SalesTask.assignee_user_id == user_id,
                    SalesTask.done_at.is_(None),
                    SalesTask.rule.not_in(DEADLINE_RULES.values()),
                )
                .order_by(SalesTask.due_at)
                .limit(FEED_TASK_LIMIT)
            )
        ).all()
    return [
        CalendarEvent(
            uid=f"sales-task-{task.id}",
            summary=f"{public_label(task.rule, task.rule_key)} · П-{number}",
            starts_at=task.due_at,
        )
        for task, number, department in rows
        if access.can_view(department)
    ]


async def _deadline_events(user_id: uuid.UUID, access: SalesAccess) -> list[CalendarEvent]:
    return [
        CalendarEvent(
            uid=f"sales-deadline-{due.inquiry_id}-{due.key.value}",
            summary=f"{RULE_LABELS[DEADLINE_RULES[due.key]]} · П-{due.number}",
            day=due.due,
        )
        for due in await group_deadlines_due(date.max)
        if due.manager_user_id == user_id and access.can_view(due.department)
    ]
