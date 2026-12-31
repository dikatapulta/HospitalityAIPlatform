"""«Мои поручения» — доработки записок, которые сотрудник поручил и которые поручили ему
(spec 0095 §5.1, #1621).

Слово основателя 17.12 (тело #1621): «служебные записки, когда главбух отправляет их на
исправление … сотрудникам бухгалтерии, — пусть сортируются по разделам „исполнено“ и „не
исполнено“, и она может заходить смотреть».

Поручение — строка цепочки доработки (`memo_revision_assignees`): одна на исполнителя. Состояние
выводится из неё самой: не передал и цепочка открыта — `open`; передал дальше или сдал своей
редакцией — `done`; пропущен поручившим, доработку забрали или записку отозвали — `dropped`.
Видит строку только поручивший и сам исполнитель — оба видят и запись (поручивший — получатель
дошедшего шага, исполнитель — с поручения, spec 0095 §7); выборка дополнительно ограничена
записями, которые сотрудник видит во «Всех» (`reading.visible_to`), — вкладка не открывает того,
чего он и так не видит. Поручения бывают у «Возврата депозита», а с флагом отеля
`memo_revisions_enabled` — у любой служебной записки (spec 0095 §5.2).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel
from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.orm import aliased

from hospitality.modules.memos.codec import memo_title
from hospitality.modules.memos.editions import latest_titles, step_note
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.modules.memos.reading import visible_to
from hospitality.modules.memos.revision_models import MemoRevisionAssignee
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

# Псевдоним: `visible_to` проверяет исполнителей своим подзапросом по той же таблице — без него
# SQLAlchemy сводит подзапрос с внешней выборкой (автокорреляция) и теряет его FROM.
Assignee = aliased(MemoRevisionAssignee)


class AssignmentState(enum.StrEnum):
    OPEN = "open"  # ждёт исполнителя: его очередь или ещё не дошла
    DONE = "done"  # передал дальше или сдал — своей редакцией
    DROPPED = "dropped"  # пропущен, доработку забрали или записку отозвали


class AssignmentRead(BaseModel):
    """Поручение доработки: записка, кто кому и когда поручил, «Что исправить», очередь и итог.
    `turn` — сейчас очередь исполнителя; `revision` — редакция, которой он передал или сдал."""

    memo_id: uuid.UUID
    number: str | None
    title: str
    memo_status: MemoStatus
    assigned_by_id: uuid.UUID
    assignee_id: uuid.UUID
    assigned_at: datetime
    position: int
    note: str
    state: AssignmentState
    turn: bool
    done_at: datetime | None
    revision: int | None


def _state(row: MemoRevisionAssignee) -> AssignmentState:
    if row.revision is not None:
        return AssignmentState.DONE
    if row.done_at is None and row.closed_at is None:
        return AssignmentState.OPEN
    return AssignmentState.DROPPED


def _mine(user_id: uuid.UUID) -> ColumnElement[bool]:
    return or_(Assignee.assigned_by_id == user_id, Assignee.user_id == user_id)


async def list_assignments(staff: StaffContext) -> list[AssignmentRead]:
    """Поручения, данные сотрудником и данные ему, во всех состояниях — сначала свежие."""
    user_id = staff.user_id
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Assignee, Memo)
                .join(Memo, Memo.id == Assignee.memo_id)
                .where(_mine(user_id), visible_to(user_id))
                .order_by(Assignee.assigned_at.desc(), Assignee.position)
            )
        ).all()
        titles = await latest_titles(session, {memo.id for _, memo in rows})
        return [
            AssignmentRead(
                memo_id=memo.id,
                number=memo.number,
                title=titles.get(memo.id) or memo_title(memo),
                memo_status=memo.status,
                assigned_by_id=row.assigned_by_id,
                assignee_id=row.user_id,
                assigned_at=row.assigned_at,
                position=row.position,
                note=step_note(row),
                state=_state(row),
                turn=(
                    _state(row) is AssignmentState.OPEN
                    and memo.status is MemoStatus.REVISING
                    and memo.revision_editor_id == row.user_id
                ),
                done_at=row.done_at,
                revision=row.revision,
            )
            for row, memo in rows
        ]


async def has_assignments(staff: StaffContext) -> bool:
    """Давал ли сотрудник поручения или получал их — показывать ли вкладку."""
    async with session_scope() as session:
        found = await session.scalar(select(exists().where(_mine(staff.user_id))))
        return bool(found)
