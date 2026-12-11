"""Новая редакция записки о возврате депозита под подтверждением (spec 0095 §5, #1397):
«Сохранить редакцию» — правит сам получатель шага проверки или решения; на доработке — тот, чья
очередь в цепочке (`revision_tasks.py`): не последний — «Готово — передать дальше», право правки
переходит к следующему; последний — «Сдать доработку», записка снова на подписи.

Два шага, как подпись (`signing.py`): `begin_revision` описывает новую редакцию
(`memo_revise`: отель, запись, хэш новой редакции — с её текстом, полями, номером и хэшем
предыдущей, `editions.py`) и открывает вызов `staff_confirm`; `complete_revision` принимает ответ
и под блокировкой записи пересчитывает — изменилось что-то, в том числе появилась чужая
редакция, — ERR-MEMO-002. Образца подписи не нужно (как у ознакомления). Подписи не
пересобираются: каждая проверяется по своей редакции; кто подписал раньше, получает пуш (кабинет).
Расчёт удержания — по правилам отеля на момент редакции (§3). В логах — id, номер редакции,
способ; без текстов, сумм и имён (§8).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    ack_ids,
    invalid_input,
    load_sheet,
    open_assignees,
    wrong_state,
)
from hospitality.modules.memos.attachments import memo_attachments
from hospitality.modules.memos.codec import ACTION_REVISE, subject
from hospitality.modules.memos.deposit import masked, ready_template
from hospitality.modules.memos.deposit_schemas import DepositRecord, calculate
from hospitality.modules.memos.editions import (
    Edition,
    Frame,
    editions,
    next_edition,
    revision_rows,
    seal_revision,
    step_note,
)
from hospitality.modules.memos.models import (
    Memo,
    MemoSignature,
    MemoStatus,
    SignatureResponse,
)
from hospitality.modules.memos.revision_models import MemoRevision, MemoRevisionAssignee
from hospitality.modules.memos.revision_schemas import RevisionDraft, RevisionSaved
from hospitality.modules.memos.revision_tasks import (
    close_task,
    current_step,
    finish_turn,
    revising_recipient,
)
from hospitality.modules.memos.route import route_of
from hospitality.modules.memos.schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.memos.service import hotel_config
from hospitality.modules.memos.signing import confirm_answer
from hospitality.platform.staff_confirm import (
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
)
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.memo_deposit_config import DepositTier
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


@dataclass(frozen=True)
class _Loaded:
    memo: Memo
    rows: list[MemoSignature]
    frame: Frame
    chain: list[Edition]
    steps: list[MemoRevisionAssignee]  # цепочка открытой доработки; правит сам — пусто


@dataclass(frozen=True)
class _Prepared:
    subject: ConfirmationSubject
    edition: Edition  # новая редакция
    assigned_by_id: uuid.UUID | None  # по чьему поручению; правит сам — None
    note: str | None  # «Что исправить» поручения


async def _load(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool = False
) -> _Loaded:
    memo, rows, acks = await load_sheet(session, staff, memo_id, lock=lock)
    frame = Frame(route_of(rows), ack_ids(acks), await memo_attachments(session, memo))
    revisions = (await revision_rows(session, [memo.id]))[memo.id]
    steps = await open_assignees(session, memo.id) if memo.status is MemoStatus.REVISING else []
    return _Loaded(memo, rows, frame, editions(memo, frame, revisions), steps)


def _tiers(config: TenantConfig) -> tuple[DepositTier, ...]:
    """Правила отеля на момент редакции; шаблон у отеля сняли — редакции нет."""
    template = ready_template(config)
    if template is None:
        raise invalid_input("template_key", "unknown_template")
    return template.tiers


def _prepare(
    loaded: _Loaded, staff: StaffContext, draft: RevisionDraft, tiers: tuple[DepositTier, ...]
) -> _Prepared:
    """Можно ли этому сотруднику править сейчас и что он подтверждает. На доработке — только
    тот, чья очередь в цепочке; иначе — не ответивший получатель шага проверки или решения.
    Открыта не последняя редакция — ERR-MEMO-002; ничего не изменилось — `unchanged`."""
    memo = loaded.memo
    if memo.status is MemoStatus.REVISING:
        if memo.revision_editor_id != staff.user_id:
            raise wrong_state()
        step = current_step(memo, loaded.steps)
        assigned_by, note = memo.revision_assigned_by_id, step_note(step)
    else:
        revising_recipient(memo, loaded.rows, staff)
        assigned_by, note = None, None
    latest = loaded.chain[-1]
    if draft.base_revision != latest.number:
        raise wrong_state()
    body = masked(draft.body)
    record = DepositRecord(fields=draft.deposit, calc=calculate(draft.deposit, tiers))
    if latest.deposit is not None and (body, draft.deposit) == (latest.body, latest.deposit.fields):
        raise invalid_input("body", "unchanged")
    edition = next_edition(memo, loaded.frame, latest, body, record)
    return _Prepared(subject(memo, ACTION_REVISE, edition.hash), edition, assigned_by, note)


async def begin_revision(
    staff: StaffContext, memo_id: uuid.UUID, draft: RevisionDraft
) -> ConfirmationRequest:
    """Открыть окно подтверждения новой редакции: проверки — до вызова."""
    tiers = _tiers(await hotel_config(staff.tenant_id))
    async with session_scope() as session:
        loaded = await _load(session, staff, memo_id)
    prepared = _prepare(loaded, staff, draft, tiers)
    return await begin_confirmation(staff, prepared.subject)


async def complete_revision(
    staff: StaffContext,
    memo_id: uuid.UUID,
    draft: RevisionDraft,
    answer: PasskeyAnswer | PasswordAnswer,
) -> RevisionSaved:
    """Принять подтверждение и записать редакцию k + 1. На доработке очередь переходит к
    следующему в цепочке; у последнего доработка закрывается, и записка снова на подписи у того
    же шага — как и после правки самим. Отказ подтверждения — ERR-AUTH-017; запись за это время
    изменилась — ERR-MEMO-002, подтверждение израсходовано."""
    tiers = _tiers(await hotel_config(staff.tenant_id))
    async with session_scope() as session:
        loaded = await _load(session, staff, memo_id)
    prepared = _prepare(loaded, staff, draft, tiers)
    proof = await confirm_answer(staff, prepared.subject, answer)
    async with session_scope() as session:
        loaded = await _load(session, staff, memo_id, lock=True)
        again = _prepare(loaded, staff, draft, tiers)
        if again.subject != prepared.subject:
            raise wrong_state()
        memo, now = loaded.memo, utc_now()
        name, job_title = await signer_identity(session, staff.user_id, staff.tenant_id)
        row = MemoRevision(
            id=uuid.uuid4(),
            tenant_id=memo.tenant_id,
            memo_id=memo.id,
            number=again.edition.number,
            editor_id=staff.user_id,
            assigned_by_id=again.assigned_by_id,
            method=proof.method.value,
            editor_name=name,
            editor_job_title=job_title,
            created_at=now,
        )
        seal_revision(row, again.edition, again.note, proof)
        session.add(row)
        handed_to: uuid.UUID | None = None
        submitted_to: uuid.UUID | None = None
        if memo.status is MemoStatus.REVISING:
            handed_to = finish_turn(memo, loaded.steps, now, again.edition.number)
            if handed_to is None:
                submitted_to = again.assigned_by_id
                await close_task(session, memo, now)
                memo.status = MemoStatus.SIGNING
        memo.updated_at = now
        signed_before = [
            user_id
            for user_id in dict.fromkeys(
                row.user_id for row in loaded.rows if row.response is SignatureResponse.SIGNED
            )
            if user_id != staff.user_id
        ]
    logger.info(
        "memo_revision_saved",
        memo_id=str(memo_id),
        revision=again.edition.number,
        method=proof.method.value,
        by_assignment=again.assigned_by_id is not None,
        handed_on=handed_to is not None,
    )
    return RevisionSaved(
        number=again.edition.number,
        handed_to_id=handed_to,
        submitted_to_id=submitted_to,
        signed_before_ids=signed_before,
    )
