"""Утреннее уведомление «Вас ждут N записок» (spec 0077 §14.3, #1381) — данные модуля.

Кому сколько ждёт и с какого времени самое старое — та же выборка, что «Ждут меня» и число
у пункта меню (`reading.box_summaries`, `demands.box_demands`): уведомление не может
назвать другое число, чем кабинет. Отметка «за эти сутки отеля разослано» — строка
`memo_digest_days`, пишется после отправки. Когда слать и куда — кабинет
(`staff_portal/memos_digest.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import date, datetime

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.memos.demands import box_demands
from hospitality.modules.memos.executors import step_people
from hospitality.modules.memos.models import MemoDigestDay
from hospitality.modules.memos.reading import box_summaries
from hospitality.modules.memos.schemas import MemoBox
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import current_tenant_id


class WaitingDigest(BaseModel):
    """Сколько ждёт сотрудника и с какого времени самое старое (§14.1, §14.2)."""

    user_id: uuid.UUID
    count: int
    oldest_since: datetime


async def waiting_digest(user_ids: Collection[uuid.UUID]) -> list[WaitingDigest]:
    """По отелю из `tenant_context`: у кого из `user_ids` «Ждут меня» не пуста. Возраст
    записки — `waiting_since` (без него — время последнего шага), требования — вручение."""
    found: list[WaitingDigest] = []
    people = await step_people(current_tenant_id())
    async with session_scope() as session:
        for user_id in user_ids:
            memos = await box_summaries(session, user_id, MemoBox.WAITING, people)
            demands = await box_demands(session, user_id, MemoBox.WAITING)
            since = [memo.waiting_since or memo.updated_at for memo in memos]
            since += [demand.created_at for demand in demands]
            if since:
                found.append(
                    WaitingDigest(user_id=user_id, count=len(since), oldest_since=min(since))
                )
    return found


async def digest_sent(day: date) -> bool:
    """Утро этих суток отеля уже разослано."""
    async with session_scope() as session:
        last = await session.scalar(select(MemoDigestDay.day))
    return last is not None and last >= day


async def mark_digest_sent(day: date) -> None:
    """Отметить сутки отеля разосланными — после отправки (канон утренней сводки)."""
    async with session_scope() as session:
        statement = insert(MemoDigestDay).values(
            tenant_id=current_tenant_id(), day=day, sent_at=utc_now()
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[MemoDigestDay.tenant_id],
                set_={"day": statement.excluded.day, "sent_at": statement.excluded.sent_at},
            )
        )
