"""Доработка записки без подтверждения (spec 0095 §5, #1397): кто вправе править, поручение
цепочкой, ход очереди, «Пропустить», «Забрать», примечания.

У «Возврата депозита» она есть всегда, у остальных служебных записок — с флагом отеля
`memo_revisions_enabled` (§5.2, #1957). Записку о выплате и записку банкета поручают только её
автору: в них — кому и сколько платят, посторонний сотрудник этого видеть не должен (spec 0117 §9).

Слово основателя 11.12 (комментарий в #1397, ответ кнопкой «Цепочкой, вместо «замка»»):
доработку поручают исполнителям по очереди, у каждого своё «Что исправить»; правит только тот,
чья очередь (`memos.revision_editor_id`), остальные видят цепочку с заданиями и пишут
примечания. Очередь двигает его редакция (`revising.py`: «Готово — передать дальше», у
последнего — «Сдать доработку») или «Пропустить» поручившим. Поручение, «Пропустить» и
«Забрать» — не подпись: без окна подтверждения, как вопрос (§3.4 spec 0077). «Что исправить» и
примечания — свободный текст: номер карты в них маскируется до шифрования (NG-3,
`deposit.masked`). В логах — id, шаг, число исполнителей; без текстов и
имён (§8).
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
from hospitality.modules.memos.codec import memo_form
from hospitality.modules.memos.deposit import STEP_CHECK, STEP_DECIDE, is_deposit, masked
from hospitality.modules.memos.editions import seal_note, seal_step_note
from hospitality.modules.memos.models import Memo, MemoKind, MemoSignature, MemoStatus
from hospitality.modules.memos.revision_models import MemoRevisionAssignee as Assignee
from hospitality.modules.memos.revision_models import MemoRevisionNote
from hospitality.modules.memos.revision_schemas import RevisionAssignment, RevisionNoteInput
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.memo_routes_config import MemoRouteKind
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Шаги, на которых записку ещё правят: после решения ГМ исполняется решённая редакция (§5).
REVISABLE_STEPS: Final = (STEP_CHECK, STEP_DECIDE)


def only_author_revises(kind: MemoRouteKind | None) -> bool:
    """Записка — сведения о заработке (выплата, банкет): поручить доработку можно только автору —
    исполнитель видит её целиком (spec 0095 §5.2, spec 0117 §9)."""
    return kind is not None and kind is not MemoRouteKind.PAYMENT


def _revisable(memo: Memo, stage: int | None, config: TenantConfig) -> bool:
    """Бывает ли у записки на этом этапе новая редакция: у «Возврата депозита» — до решения ГМ,
    у остальных служебных — на любом этапе, если отель включил доработку (§5.2)."""
    if is_deposit(memo):
        return stage in REVISABLE_STEPS
    return memo.kind is MemoKind.MEMO and config.memo_revisions_enabled


def revising_recipient(
    memo: Memo, rows: list[MemoSignature], staff: StaffContext, config: TenantConfig
) -> None:
    """«Изменить» и «Поручить доработку» — не ответивший получатель текущего этапа записки на
    подписи (§5, §5.2). До своего этапа — ERR-MEMO-001 (записки он не видит), иначе не по
    статусу, не тот шаг или уже ответил — ERR-MEMO-002."""
    own = own_signer_row(memo, rows, staff.user_id)
    if own is None or not reached(memo, own):
        raise not_found()
    if (
        memo.status is not MemoStatus.SIGNING
        or own.response is not None
        or own.stage != memo.current_stage
        or not _revisable(memo, own.stage, config)
    ):
        raise wrong_state()


def may_edit(
    memo: Memo, rows: list[MemoSignature], staff: StaffContext, config: TenantConfig
) -> None:
    """Вправе ли сотрудник править записку сейчас: на доработке — тот, чья очередь в цепочке,
    иначе — `revising_recipient`. Начатая доработка заканчивается и при снятом флаге."""
    if memo.status is not MemoStatus.REVISING:
        revising_recipient(memo, rows, staff, config)
    elif memo.revision_editor_id != staff.user_id:
        raise wrong_state()


def current_step(memo: Memo, steps: list[Assignee]) -> Assignee:
    """Строка того, чья очередь; цепочка без неё — ERR-MEMO-002."""
    for step in steps:
        if step.user_id == memo.revision_editor_id and step.done_at is None:
            return step
    raise wrong_state()


def finish_turn(
    memo: Memo, steps: list[Assignee], now: datetime, revision: int | None
) -> uuid.UUID | None:
    """Ход очереди: исполнитель, чья очередь, передал дальше с редакцией `revision` или его
    пропустили (`revision` None). Возвращает следующего — у него теперь право правки; цепочка
    кончилась — None, доработку закрывает вызывающий (`close_task`)."""
    step = current_step(memo, steps)
    step.done_at, step.revision = now, revision
    following = next((row for row in steps if row.done_at is None), None)
    if following is None:
        return None
    memo.revision_editor_id, memo.revision_locked_at = following.user_id, now
    return following.user_id


async def close_task(session: AsyncSession, memo: Memo, now: datetime) -> uuid.UUID | None:
    """Закрыть открытую доработку — сдача последним, «Пропустить» последнего, «Забрать» или отзыв
    автором: строки цепочки закрываются и остаются, право правки снимается. Возвращает, чья
    была очередь."""
    for row in await open_assignees(session, memo.id):
        row.closed_at = now
    turn = memo.revision_editor_id
    memo.revision_assigned_by_id = None
    memo.revision_note_ciphertext = None
    memo.revision_assigned_at = None
    memo.revision_editor_id = None
    memo.revision_locked_at = None
    return turn


async def assign_revision(
    staff: StaffContext, memo_id: uuid.UUID, assignment: RevisionAssignment
) -> uuid.UUID:
    """«Поручить доработку» цепочкой действующих сотрудников отеля (автору тоже, себе — нет: для
    этого «Изменить»): записка в `revising` и стоит, как на вопросе; право правки — у первого.
    Ушедший или сам поручающий — ERR-PLATFORM-002 (`not_a_member`, `self_assigned`); не автор у
    записки о выплате или банкете — `author_revises`.
    Возвращает первого — ему пуш; остальным — когда дойдёт их очередь."""
    active = await active_members(staff.tenant_id)
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, staff.tenant_id)
    async with session_scope() as session:
        memo, rows, _ = await load_sheet(session, staff, memo_id, lock=True)
        revising_recipient(memo, rows, staff, config)
        form = memo_form(memo)
        author_only = only_author_revises(None if form is None else form.kind)
        for step in assignment.steps:
            if step.user_id == staff.user_id:
                raise invalid_input("steps", "self_assigned")
            if step.user_id not in active:
                raise invalid_input("steps", "not_a_member")
            if author_only and step.user_id != memo.author_id:
                raise invalid_input("steps", "author_revises")
        now = utc_now()
        first = assignment.steps[0].user_id
        memo.status = MemoStatus.REVISING
        memo.revision_assigned_by_id = staff.user_id
        memo.revision_assigned_at = now
        memo.revision_editor_id, memo.revision_locked_at = first, now
        memo.updated_at = now
        for position, step in enumerate(assignment.steps, start=1):
            row = Assignee(
                id=uuid.uuid4(),
                tenant_id=memo.tenant_id,
                memo_id=memo.id,
                user_id=step.user_id,
                assigned_by_id=staff.user_id,
                assigned_at=now,
                position=position,
            )
            row.note_ciphertext = seal_step_note(row, masked(step.note))
            session.add(row)
        stage = memo.current_stage
    logger.info(
        "memo_revision_assigned",
        memo_id=str(memo_id),
        stage=stage,
        assignees=len(assignment.steps),
    )
    return first


async def _assigned_task(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID
) -> tuple[Memo, list[Assignee]]:
    """Запись под блокировкой в `revising` и её цепочка — только поручившему; иначе
    ERR-MEMO-002."""
    memo, _, _ = await load_sheet(session, staff, memo_id, lock=True)
    if memo.status is not MemoStatus.REVISING or memo.revision_assigned_by_id != staff.user_id:
        raise wrong_state()
    return memo, await open_assignees(session, memo.id)


async def skip_revision(staff: StaffContext, memo_id: uuid.UUID) -> uuid.UUID | None:
    """«Пропустить» — поручивший пропускает того, чья очередь (заболел, в отпуске): очередь у
    следующего. Пропущен последний — как «Сдать доработку» без правок: записка снова на подписи
    у того же шага. Не поручивший — ERR-MEMO-002. Возвращает следующего — ему пуш; None —
    доработка закрыта."""
    async with session_scope() as session:
        memo, steps = await _assigned_task(session, staff, memo_id)
        now = utc_now()
        following = finish_turn(memo, steps, now, revision=None)
        if following is None:
            await close_task(session, memo, now)
            memo.status = MemoStatus.SIGNING
        memo.updated_at = now
    logger.info("memo_revision_skipped", memo_id=str(memo_id), closed=following is None)
    return following


async def recall_revision(staff: StaffContext, memo_id: uuid.UUID) -> uuid.UUID | None:
    """«Забрать доработку» — поручивший, в любой момент: записка снова на подписи у того же
    шага, сданные редакции остаются. Не поручивший — ERR-MEMO-002. Возвращает, чья была
    очередь, — ему пуш."""
    async with session_scope() as session:
        memo, _ = await _assigned_task(session, staff, memo_id)
        now = utc_now()
        turn = await close_task(session, memo, now)
        memo.status = MemoStatus.SIGNING
        memo.updated_at = now
    logger.info("memo_revision_recalled", memo_id=str(memo_id))
    return turn


async def add_revision_note(
    staff: StaffContext, memo_id: uuid.UUID, note: RevisionNoteInput
) -> list[uuid.UUID]:
    """Примечание к открытой доработке — поручивший и любой исполнитель цепочки; остальным —
    ERR-MEMO-002. Не подпись и не часть записки. Возвращает остальных участников доработки —
    кому пуш."""
    async with session_scope() as session:
        memo, _, _ = await load_sheet(session, staff, memo_id, lock=True)
        if memo.status is not MemoStatus.REVISING:
            raise wrong_state()
        assigned_by = memo.revision_assigned_by_id
        party = [
            *([assigned_by] if assigned_by is not None else []),
            *(row.user_id for row in await open_assignees(session, memo.id)),
        ]
        if staff.user_id not in party:
            raise wrong_state()
        row = MemoRevisionNote(
            id=uuid.uuid4(), tenant_id=memo.tenant_id, memo_id=memo.id, author_id=staff.user_id
        )
        row.note_ciphertext = seal_note(row, masked(note.text))
        row.created_at = utc_now()
        session.add(row)
    logger.info("memo_revision_note_added", memo_id=str(memo_id))
    return [user_id for user_id in dict.fromkeys(party) if user_id != staff.user_id]
