"""Новая редакция записки под подтверждением (spec 0095 §5, #1397, #1957): «Сохранить редакцию» —
правит сам получатель текущего этапа; на доработке — тот, чья очередь в цепочке
(`revision_tasks.py`): не последний — «Готово — передать дальше», право правки переходит к
следующему; последний — «Сдать доработку», записка снова на подписи.

Два шага, как подпись (`signing.py`): `begin_revision` описывает новую редакцию
(`memo_revise`: отель, запись, хэш новой редакции — с её заголовком, текстом, полями, вложениями,
номером и хэшем предыдущей, `editions.py`) и открывает вызов `staff_confirm`; `complete_revision`
принимает ответ и под блокировкой записи пересчитывает — изменилось что-то, в том числе появилась
чужая редакция или подменили приложенный файл, — ERR-MEMO-002. Образца подписи не нужно (как у
ознакомления). Подписи не пересобираются: каждая проверяется по своей редакции; кто подписал
раньше, получает пуш (кабинет), а утверждающий подтверждает новую сам (`approvals.py`, §5.2).

Что правится, решает вид записки (§5.2): заголовок выплаты и банкета задан порядком, расчёт
банкета — данными мероприятия, удержание у «Возврата депозита» считается по правилам отеля на момент
редакции (§3). Текст закупки ведёт её форма — отказ передаёт кабинет функцией `on_text`, модуль о
соседях не знает (`pairing.py`). Маршрут и ознакомление не правятся ни у кого. В логах — id, номер
редакции, способ; без текстов, сумм и имён (§8).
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
from hospitality.modules.memos.approvals import request_approvals
from hospitality.modules.memos.attachment_schemas import MAX_REVISION_FILES, MemoAttachmentRead
from hospitality.modules.memos.attachments import (
    memo_attachments,
    read_attachments,
    require_basis,
)
from hospitality.modules.memos.codec import ACTION_REVISE, memo_form, subject
from hospitality.modules.memos.deposit import is_deposit, masked, ready_template
from hospitality.modules.memos.deposit_schemas import DepositRecord, calculate
from hospitality.modules.memos.editions import (
    Edition,
    Frame,
    editions,
    next_edition,
    placed,
    revision_rows,
    seal_revision,
    step_note,
)
from hospitality.modules.memos.models import (
    Memo,
    MemoAttachment,
    MemoSignature,
    MemoStatus,
    SignatureResponse,
)
from hospitality.modules.memos.pairing import DraftHook
from hospitality.modules.memos.revision_files import edits_title_and_files, staged_rows
from hospitality.modules.memos.revision_models import MemoRevision, MemoRevisionAssignee
from hospitality.modules.memos.revision_schemas import RevisionDraft, RevisionSaved
from hospitality.modules.memos.revision_tasks import (
    close_task,
    current_step,
    finish_turn,
    may_edit,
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
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


@dataclass(frozen=True)
class _Loaded:
    memo: Memo
    rows: list[MemoSignature]
    frame: Frame
    chain: list[Edition]
    steps: list[MemoRevisionAssignee]  # цепочка открытой доработки; правит сам — пусто
    staged: dict[uuid.UUID, MemoAttachment]  # файлы, приложенные правящим к этой редакции
    staged_files: list[MemoAttachmentRead]


@dataclass(frozen=True)
class _Prepared:
    subject: ConfirmationSubject
    edition: Edition  # новая редакция
    assigned_by_id: uuid.UUID | None  # по чьему поручению; правит сам — None
    note: str | None  # «Что исправить» поручения
    text_changed: bool  # заголовок или текст, а не одни вложения и поля


async def _load(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool = False
) -> _Loaded:
    memo, rows, acks = await load_sheet(session, staff, memo_id, lock=lock)
    frame = Frame(route_of(rows), ack_ids(acks), await memo_attachments(session, memo))
    revisions = (await revision_rows(session, [memo.id]))[memo.id]
    steps = await open_assignees(session, memo.id) if memo.status is MemoStatus.REVISING else []
    staged = await staged_rows(session, memo.id, staff.user_id)
    return _Loaded(
        memo,
        rows,
        frame,
        editions(memo, frame, revisions),
        steps,
        {row.id: row for row in staged},
        await read_attachments(staged),
    )


def _deposit(memo: Memo, draft: RevisionDraft, config: TenantConfig) -> DepositRecord | None:
    """Поля «Возврата депозита» с расчётом по правилам отеля на момент редакции; шаблон у отеля
    сняли — редакции нет (`unknown_template`). У остальных записок полей нет."""
    if not is_deposit(memo):
        if draft.deposit is not None:
            raise invalid_input("deposit", "not_deposit_template")
        return None
    template = ready_template(config)
    if template is None:
        raise invalid_input("template_key", "unknown_template")
    if draft.deposit is None:
        raise invalid_input("deposit", "required")
    return DepositRecord(fields=draft.deposit, calc=calculate(draft.deposit, template.tiers))


def _title(memo: Memo, latest: Edition, draft: RevisionDraft) -> str:
    """Заголовок редакции; у выплаты и записки банкета его ведёт порядок (spec 0117 §9) — новый не
    принимается (`title_by_route`)."""
    if draft.title is None:
        return latest.title
    form = memo_form(memo)
    title = masked(draft.title) if _masks_text(memo) else draft.title
    if form is not None and form.own_route and title != latest.title:
        raise invalid_input("title", "title_by_route")
    return title


def _masks_text(memo: Memo) -> bool:
    """Номер карты маскируется там же, где в черновике (`service._write_draft`): возврат депозита,
    выплаты, банкет (NG-3)."""
    form = memo_form(memo)
    return is_deposit(memo) or (form is not None and form.own_route)


def _files(
    loaded: _Loaded, draft: RevisionDraft, config: TenantConfig
) -> tuple[MemoAttachmentRead, ...]:
    """«Приложения» новой редакции по порядку: из файлов записки — любой её редакции — и
    приложенных правящим. Чужой или убранный — `unknown_attachment`; у денежной и возврата
    последний файл не убрать — `basis_required`, как у отправки (spec 0077 §5.2)."""
    latest = loaded.chain[-1]
    if draft.attachment_ids is None:
        return latest.attachments
    pool = {item.id: item for item in (*loaded.frame.attachments, *loaded.staged_files)}
    if any(file_id not in pool for file_id in draft.attachment_ids):
        raise invalid_input("attachment_ids", "unknown_attachment")
    files = placed(pool[file_id] for file_id in draft.attachment_ids)
    added = sum(item.revision > 1 for item in loaded.frame.attachments)
    if added + sum(item.id in loaded.staged for item in files) > MAX_REVISION_FILES:
        raise invalid_input("attachment_ids", "too_many_revision_files")
    require_basis(loaded.memo, config, list(files))
    return files


def _prepare(
    loaded: _Loaded, staff: StaffContext, draft: RevisionDraft, config: TenantConfig
) -> _Prepared:
    """Можно ли этому сотруднику править сейчас (`may_edit`) и что он подтверждает. Открыта не
    последняя редакция — ERR-MEMO-002; ничего не изменилось — `unchanged`."""
    memo, latest = loaded.memo, loaded.chain[-1]
    may_edit(memo, loaded.rows, staff, config)
    if draft.base_revision != latest.number:
        raise wrong_state()
    if not edits_title_and_files(memo, config) and (
        draft.title is not None or draft.attachment_ids is not None
    ):
        raise invalid_input("attachment_ids", "revisions_disabled")
    record = _deposit(memo, draft, config)
    title = _title(memo, latest, draft)
    body = masked(draft.body) if _masks_text(memo) else draft.body
    files = _files(loaded, draft, config)
    text_changed = (title, body) != (latest.title, latest.body)
    same_fields = record is None or (
        latest.deposit is not None and record.fields == latest.deposit.fields
    )
    same_files = [item.id for item in files] == [item.id for item in latest.attachments]
    if not text_changed and same_fields and same_files:
        raise invalid_input("body", "unchanged")
    edition = next_edition(memo, loaded.frame, latest, body, record, title=title, attachments=files)
    assigned_by, note = None, None
    if memo.status is MemoStatus.REVISING:
        assigned_by = memo.revision_assigned_by_id
        note = step_note(current_step(memo, loaded.steps))
    return _Prepared(
        subject(memo, ACTION_REVISE, edition.hash), edition, assigned_by, note, text_changed
    )


async def begin_revision(
    staff: StaffContext,
    memo_id: uuid.UUID,
    draft: RevisionDraft,
    *,
    on_text: DraftHook | None = None,
) -> ConfirmationRequest:
    """Открыть окно подтверждения новой редакции: проверки — до вызова. `on_text` — у записки, чей
    текст ведёт форма другого раздела, правка текста откажет (`pairing`)."""
    config = await hotel_config(staff.tenant_id)
    async with session_scope() as session:
        loaded = await _load(session, staff, memo_id)
        prepared = _prepare(loaded, staff, draft, config)
        if on_text is not None and prepared.text_changed:
            await on_text(session, memo_id)
    return await begin_confirmation(staff, prepared.subject)


def _adopt(loaded: _Loaded, edition: Edition) -> None:
    """Приложенные файлы, вошедшие в редакцию, — теперь часть записки; невошедшие остаются
    приложенными: их уберёт правивший или проход хранения."""
    for item in edition.attachments:
        row = loaded.staged.get(item.id)
        if row is not None:
            row.staged_by_id, row.revision, row.position = None, edition.number, item.position


async def complete_revision(
    staff: StaffContext,
    memo_id: uuid.UUID,
    draft: RevisionDraft,
    answer: PasskeyAnswer | PasswordAnswer,
    *,
    on_text: DraftHook | None = None,
) -> RevisionSaved:
    """Принять подтверждение и записать редакцию k + 1. На доработке очередь переходит к
    следующему в цепочке; у последнего доработка закрывается, и записка снова на подписи у того
    же шага — как и после правки самим. Утверждающим, подписавшим раньше, заводится подтверждение
    (§5.2). Отказ подтверждения — ERR-AUTH-017; запись за это время изменилась — ERR-MEMO-002,
    подтверждение израсходовано."""
    config = await hotel_config(staff.tenant_id)
    async with session_scope() as session:
        loaded = await _load(session, staff, memo_id)
    prepared = _prepare(loaded, staff, draft, config)
    proof = await confirm_answer(staff, prepared.subject, answer)
    async with session_scope() as session:
        loaded = await _load(session, staff, memo_id, lock=True)
        again = _prepare(loaded, staff, draft, config)
        if again.subject != prepared.subject:
            raise wrong_state()
        memo, now = loaded.memo, utc_now()
        if on_text is not None and again.text_changed:
            await on_text(session, memo.id)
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
        seal_revision(row, again.edition, loaded.chain[-1], again.note, proof)
        session.add(row)
        _adopt(loaded, again.edition)
        handed_to: uuid.UUID | None = None
        submitted_to: uuid.UUID | None = None
        if memo.status is MemoStatus.REVISING:
            handed_to = finish_turn(memo, loaded.steps, now, again.edition.number)
            if handed_to is None:
                submitted_to = again.assigned_by_id
                await close_task(session, memo, now)
                memo.status = MemoStatus.SIGNING
        memo.updated_at = now
        approvers = await request_approvals(
            session,
            memo,
            loaded.rows,
            config.memo_approver_ids,
            staff.user_id,
            again.edition.number,
            now,
        )
        # У кого подписей две (шаги 1 и 3 «Возврата депозита»), назовут последнюю: лист — по шагам.
        signed_before = {
            row.user_id: row.revision
            for row in loaded.rows
            if row.response is SignatureResponse.SIGNED
            and row.user_id != staff.user_id
            and row.user_id not in approvers
        }
    logger.info(
        "memo_revision_saved",
        memo_id=str(memo_id),
        revision=again.edition.number,
        method=proof.method.value,
        by_assignment=again.assigned_by_id is not None,
        handed_on=handed_to is not None,
        approvals=len(approvers),
    )
    return RevisionSaved(
        number=again.edition.number,
        handed_to_id=handed_to,
        submitted_to_id=submitted_to,
        signed_before=signed_before,
        # Цепочка ещё идёт — подтверждать рано: впереди следующая редакция.
        approver_ids=approvers if handed_to is None else [],
    )
