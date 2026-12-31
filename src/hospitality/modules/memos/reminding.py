"""«Напомнить» (spec 0077 §14.4, #1381): автор — не подписавшим текущего этапа, спросивший —
автору, ждущему ответа на вопрос. Утверждающему, который не подтвердил правку после своей подписи
(spec 0095 §5.2), — вместе с подписантами этапа.

Согласованная денежная записка (spec 0117 §5) — автор, людям открытого шага исполнения.

Раз в день отеля на запись и шаг: время последнего — `memos.reminded_at`, проверка под
блокировкой записи (как у ознакомления, §13.5). Напоминание до начала нынешнего шага не
в счёт (`route.step_started`). Пуши шлёт кабинет; модуль отдаёт, кому. Напоминание — не шаг
записи: `updated_at` (порядок «Моих» и «Всех») оно не двигает. В логах — id и число.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING

from pydantic import BaseModel
from sqlalchemy import update

from hospitality.modules.memos.access import load_visible, wrong_state
from hospitality.modules.memos.approvals import open_approvals
from hospitality.modules.memos.cards import load_questions
from hospitality.modules.memos.execution_state import execution_rows, progress
from hospitality.modules.memos.executors import step_people
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.modules.memos.route import step_reminded_at, waiting_rows
from hospitality.modules.memos.service import hotel_config
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


class MemoReminder(BaseModel):
    """Кому пуш «Напоминание» и о чём: `to_author` — автору об ответе, `to_execute` —
    бухгалтерии об исполнении, иначе — о подписи; из них `approver_ids` — о правке, которую
    утверждающему подтвердить (spec 0095 §5.2)."""

    number: str
    to_author: bool
    to_execute: bool = False
    user_ids: list[uuid.UUID]
    approver_ids: list[uuid.UUID] = []


def same_hotel_day(moment: datetime, now: datetime, zone: tzinfo) -> bool:
    """Одни сутки отеля: «Уже напоминали сегодня» — по календарю отеля, а не 24 часами."""
    return moment.astimezone(zone).date() == now.astimezone(zone).date()


async def remind(staff: StaffContext, memo_id: uuid.UUID) -> MemoReminder:
    """«Напомнить»: автору при `signing` — пуш не подписавшим текущего этапа, спросившему при
    открытом вопросе — автору, автору согласованной денежной — людям открытого шага исполнения
    (spec 0117 §5). Не участнику — ERR-MEMO-001; участнику не на своём шаге и повтор в те же
    сутки отеля — ERR-MEMO-002."""
    zone = (await hotel_config(staff.tenant_id)).tzinfo
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id, lock=True)
        questions = (await load_questions(session, [memo.id]))[memo.id]
        targets: list[uuid.UUID] = []
        approving: list[uuid.UUID] = []
        executing = progress(memo, (await execution_rows(session, [memo.id]))[memo.id])
        since = executing.since if executing is not None else None
        if memo.status is MemoStatus.SIGNING and memo.author_id == staff.user_id:
            waiting = [row.user_id for row in waiting_rows(rows, memo.current_stage)]
            # Утверждающий ещё не подтвердил правку после своей подписи (spec 0095 §5.2).
            asked = [row.user_id for row in await open_approvals(session, memo.id)]
            approving = [user_id for user_id in asked if user_id not in waiting]
            targets = [*waiting, *approving]
        elif memo.status is MemoStatus.QUESTION:
            asker = max(
                (q for q in questions if q.answered_at is None),
                key=lambda q: q.asked_at,
                default=None,
            )
            if asker is not None and asker.asked_by_id == staff.user_id:
                targets = [memo.author_id]
        elif executing is not None and executing.open_step and memo.author_id == staff.user_id:
            on_step = (await step_people(staff.tenant_id)).get(executing.open_step.key, ())
            targets = [user_id for user_id in on_step if user_id != staff.user_id]
        if not targets or memo.number is None:
            raise wrong_state()
        now = utc_now()
        last = step_reminded_at(memo, rows, questions, since)
        if last is not None and same_hotel_day(last, now, zone):
            raise wrong_state()
        # Явный `updated_at`: иначе `onupdate` сдвинул бы записку вверх «Моих» и «Всех».
        await session.execute(
            update(Memo)
            .where(Memo.id == memo.id)
            .values(reminded_at=now, updated_at=Memo.updated_at)
        )
    to_author = memo.status is MemoStatus.QUESTION
    logger.info("memo_reminded", memo_id=str(memo_id), to_author=to_author, targets=len(targets))
    return MemoReminder(
        number=memo.number,
        to_author=to_author,
        to_execute=memo.status is MemoStatus.APPROVED,
        user_ids=targets,
        approver_ids=approving,
    )
