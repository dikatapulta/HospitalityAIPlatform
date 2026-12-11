"""Доработка записки о возврате депозита без подтверждения (spec 0095 §5, #1397): поручение,
замок правки, «Отпустить», «Забрать», примечания.

Поправка слова основателя 10.12 (комментарий в #1397, ответ кнопкой «Правит один, другие —
примечания»): доработку поручают одному или нескольким; правит один — «Взять на правку» ставит
замок, остальные видят, кто правит, и пишут примечания. Замок снимают сдача редакции
(`revising.py`), «Отпустить» и «Забрать доработку» поручившим. Поручение — не подпись: без окна
подтверждения, как вопрос (§3.4 spec 0077). Новая редакция — только под подтверждением
(`revising.py`). В логах — id, шаг, число исполнителей; без текстов и имён (§8).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    active_members,
    invalid_input,
    load_sheet,
    not_found,
    open_assignees,
    own_signer_row,
    reached,
    wrong_state,
)
from hospitality.modules.memos.deposit import STEP_CHECK, STEP_DECIDE, is_deposit
from hospitality.modules.memos.editions import seal_note, seal_task_note
from hospitality.modules.memos.models import Memo, MemoSignature, MemoStatus
from hospitality.modules.memos.revision_models import MemoRevisionAssignee as Assignee
from hospitality.modules.memos.revision_models import MemoRevisionNote
from hospitality.modules.memos.revision_schemas import RevisionAssignment, RevisionNoteInput
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Шаги, на которых записку ещё правят: после решения ГМ исполняется решённая редакция (§5).
REVISABLE_STEPS: Final = (STEP_CHECK, STEP_DECIDE)


def revising_recipient(memo: Memo, rows: list[MemoSignature], staff: StaffContext) -> None:
    """«Изменить» и «Поручить доработку» — не ответивший получатель текущего шага проверки или
    решения записки о возврате на подписи (§5). До своего шага — ERR-MEMO-001 (записки он не
    видит), иначе не по статусу, не тот шаг или уже ответил — ERR-MEMO-002."""
    own = own_signer_row(memo, rows, staff.user_id)
    if own is None or not reached(memo, own):
        raise not_found()
    if (
        not is_deposit(memo)
        or memo.status is not MemoStatus.SIGNING
        or own.response is not None
        or own.stage != memo.current_stage
        or own.stage not in REVISABLE_STEPS
    ):
        raise wrong_state()


async def close_task(session: AsyncSession, memo: Memo, now: datetime) -> list[uuid.UUID]:
    """Закрыть открытую доработку — сдача, «Забрать» или отзыв автором: поручение и замок
    снимаются, строки исполнителей остаются закрытыми. Возвращает, кому она была поручена."""
    assignees = await open_assignees(session, memo.id)
    for row in assignees:
        row.closed_at = now
    memo.revision_assigned_by_id = None
    memo.revision_note_ciphertext = None
    memo.revision_assigned_at = None
    memo.revision_editor_id = None
    memo.revision_locked_at = None
    return [row.user_id for row in assignees]


async def assign_revision(
    staff: StaffContext, memo_id: uuid.UUID, assignment: RevisionAssignment
) -> list[uuid.UUID]:
    """«Поручить доработку» одному или нескольким действующим сотрудникам отеля (автору тоже,
    себе — нет: для этого «Изменить»): записка в `revising` и стоит, как на вопросе. Ушедший
    или сам поручающий — ERR-PLATFORM-002 (`not_a_member`, `self_assigned`). Возвращает
    исполнителей — кому пуш."""
    active = await active_members(staff.tenant_id)
    async with session_scope() as session:
        memo, rows, _ = await load_sheet(session, staff, memo_id, lock=True)
        revising_recipient(memo, rows, staff)
        for user_id in assignment.assignee_ids:
            if user_id == staff.user_id:
                raise invalid_input("assignee_ids", "self_assigned")
            if user_id not in active:
                raise invalid_input("assignee_ids", "not_a_member")
        now = utc_now()
        memo.status = MemoStatus.REVISING
        memo.revision_assigned_by_id = staff.user_id
        memo.revision_note_ciphertext = seal_task_note(memo, assignment.note)
        memo.revision_assigned_at = now
        memo.revision_editor_id = None
        memo.revision_locked_at = None
        memo.updated_at = now
        session.add_all(
            Assignee(
                tenant_id=memo.tenant_id,
                memo_id=memo.id,
                user_id=user_id,
                assigned_by_id=staff.user_id,
                assigned_at=now,
            )
            for user_id in assignment.assignee_ids
        )
        stage = memo.current_stage
    logger.info(
        "memo_revision_assigned",
        memo_id=str(memo_id),
        stage=stage,
        assignees=len(assignment.assignee_ids),
    )
    return list(assignment.assignee_ids)


async def _open_task(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID
) -> tuple[Memo, list[uuid.UUID]]:
    """Запись под блокировкой в `revising` и её исполнители; иначе ERR-MEMO-002."""
    memo, _, _ = await load_sheet(session, staff, memo_id, lock=True)
    if memo.status is not MemoStatus.REVISING:
        raise wrong_state()
    return memo, [row.user_id for row in await open_assignees(session, memo.id)]


async def take_revision(staff: StaffContext, memo_id: uuid.UUID) -> None:
    """«Взять на правку» — исполнитель открытой доработки, пока никто другой не правит; повтор
    своим — ничего не меняет. Правит другой или не исполнитель — ERR-MEMO-002."""
    async with session_scope() as session:
        memo, assignees = await _open_task(session, staff, memo_id)
        if staff.user_id not in assignees or memo.revision_editor_id not in (None, staff.user_id):
            raise wrong_state()
        if memo.revision_editor_id is None:
            memo.revision_editor_id = staff.user_id
            memo.revision_locked_at = utc_now()
    logger.info("memo_revision_taken", memo_id=str(memo_id))


async def release_revision(staff: StaffContext, memo_id: uuid.UUID) -> None:
    """«Отпустить» — правящий снимает замок без новой редакции; не он — ERR-MEMO-002."""
    async with session_scope() as session:
        memo, _ = await _open_task(session, staff, memo_id)
        if memo.revision_editor_id != staff.user_id:
            raise wrong_state()
        memo.revision_editor_id = None
        memo.revision_locked_at = None
    logger.info("memo_revision_released", memo_id=str(memo_id))


async def recall_revision(staff: StaffContext, memo_id: uuid.UUID) -> list[uuid.UUID]:
    """«Забрать доработку» — поручивший: записка снова на подписи у того же шага, замок
    снимается и чужой. Не поручивший — ERR-MEMO-002. Возвращает исполнителей — кому пуш."""
    async with session_scope() as session:
        memo, _ = await _open_task(session, staff, memo_id)
        if memo.revision_assigned_by_id != staff.user_id:
            raise wrong_state()
        now = utc_now()
        assignees = await close_task(session, memo, now)
        memo.status = MemoStatus.SIGNING
        memo.updated_at = now
    logger.info("memo_revision_recalled", memo_id=str(memo_id), assignees=len(assignees))
    return assignees


async def add_revision_note(
    staff: StaffContext, memo_id: uuid.UUID, note: RevisionNoteInput
) -> list[uuid.UUID]:
    """Примечание к открытой доработке — поручивший и исполнители; остальным — ERR-MEMO-002.
    Не подпись и не часть записки. Возвращает остальных участников доработки — кому пуш."""
    async with session_scope() as session:
        memo, assignees = await _open_task(session, staff, memo_id)
        assigned_by = memo.revision_assigned_by_id
        party = [*([assigned_by] if assigned_by is not None else []), *assignees]
        if staff.user_id not in party:
            raise wrong_state()
        row = MemoRevisionNote(
            id=uuid.uuid4(), tenant_id=memo.tenant_id, memo_id=memo.id, author_id=staff.user_id
        )
        row.note_ciphertext = seal_note(row, note.text)
        row.created_at = utc_now()
        session.add(row)
    logger.info("memo_revision_note_added", memo_id=str(memo_id))
    return [user_id for user_id in dict.fromkeys(party) if user_id != staff.user_id]
