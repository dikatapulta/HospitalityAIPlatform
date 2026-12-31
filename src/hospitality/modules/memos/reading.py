"""Карточка и реестр записей (spec 0077 §5): только участнику, тексты расшифрованы.

Карточку собирает `cards.py`: каждое доказательство проверено против нынешнего
содержимого — текст, правленый в базе мимо приложения, даёт `mismatch` у подписей
ключом и `content_intact = False`. Открытие отправленной записи пишет строку журнала
просмотров — одну на сотрудника в сутки отеля, а карточка читает последние
`MAX_VIEWS_READ` строк и их общее число (sec#35: открытие циклом не раздувает журнал и
не тормозит карточку другим); выгрузки архива с этой запиской карточка называет (spec
0088 §5).

Ознакомляемый (§13.4) видит текст, ход подписей и свою отметку — без вопросов, просмотров,
чужих отметок и выбора черновика. У записки с редакциями (spec 0095 §5) карточка несёт их, открытую
доработку, примечания и подтверждения утверждающих; исполнитель доработки видит записку с поручения
и до сдачи держит её в «Ждут меня», утверждающий — пока не подтвердит правку (§5.2). Бухгалтерия
видит согласованную денежную записку на своём шаге исполнения и держит её в «Ждут меня» до отметки
(spec 0117 §5, `executors.py`); ознакомляемый исполнения не видит ни на карточке, ни строкой списка
(§9).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Final, cast

from sqlalchemy import ColumnElement, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    ACK_ISSUED_STATUSES,
    acks_issued,
    archived_at,
    is_revision_assignee,
    is_signing_party,
    load_sheet,
    open_assignees,
)
from hospitality.modules.memos.ack_schemas import AcknowledgementRead
from hospitality.modules.memos.approvals import approval_rows, open_approvals
from hospitality.modules.memos.approving import APPROVABLE
from hospitality.modules.memos.attachments import attachment_counts, memo_attachments
from hospitality.modules.memos.banquet_closing import closing_of, read_closed
from hospitality.modules.memos.banquet_store import rejected_numbers
from hospitality.modules.memos.banquets import read_banquet
from hospitality.modules.memos.cards import (
    key_histories,
    load_questions,
    open_card,
    signature_samples,
    signed_card,
    summary_fields,
)
from hospitality.modules.memos.editions import (
    latest_titles,
    note_rows,
    note_text,
    revision_rows,
    step_note,
)
from hospitality.modules.memos.execution_state import execution_rows
from hospitality.modules.memos.executors import (
    StepPeople,
    awaits_mark,
    is_executor,
    own_steps,
    seen_by_executor,
    step_people,
)
from hospitality.modules.memos.exports import read_exports
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoArchiveExport,
    MemoQuestion,
    MemoSignature,
    MemoStatus,
    MemoView,
    SignatureRole,
)
from hospitality.modules.memos.reminding import same_hotel_day
from hospitality.modules.memos.replacing import replaced_by
from hospitality.modules.memos.revision_files import read_staged, staged_rows
from hospitality.modules.memos.revision_models import MemoRevisionApproval, MemoRevisionAssignee
from hospitality.modules.memos.revision_schemas import (
    MemoRevisionRead,
    RevisionNoteRead,
    RevisionStepRead,
    RevisionTaskRead,
)
from hospitality.modules.memos.route import signed_ids, waiting_rows
from hospitality.modules.memos.schemas import (
    ArchiveExportRead,
    MemoBox,
    MemoCard,
    MemoParticipants,
    MemoSummary,
    ViewRead,
)
from hospitality.modules.memos.service import hotel_config
from hospitality.shared.db import session_scope, utc_now

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

# Строк «Просмотров» в карточке — последние столько; всего — числом `MemoCard.views_total`.
MAX_VIEWS_READ: Final = 50
_EXPORT_FIELDS: Final = set(ArchiveExportRead.model_fields)
# Чего ознакомляемый не видит (§13.4): переписки, журнала, выбора черновика.
_HIDDEN_FROM_ACKNOWLEDGER: Final[dict[str, object]] = {
    "questions": [],
    "views": [],
    "views_total": 0,
    "ack_service_keys": [],
    "ack_user_ids": [],
    "ack_reminded_at": None,
    "revision_task": None,
    "revision_notes": [],
    "approvals": [],
    "unapproved_ids": [],
    "execution": None,
}


async def _archive_exports(session: AsyncSession, memo: Memo) -> list[MemoArchiveExport]:
    """Выгрузки архива месяца, в котором записка завершена, и выгрузки за период, в которые
    она вошла (spec 0088 §5, §3.1)."""
    completed_at = archived_at(memo)
    if completed_at is None:
        return []
    exports = await session.scalars(
        select(MemoArchiveExport)
        .where(
            or_(
                MemoArchiveExport.selection.is_(None)
                & (MemoArchiveExport.period_start <= completed_at)
                & (MemoArchiveExport.period_end > completed_at),
                MemoArchiveExport.memo_ids.contains([memo.id]),
            )
        )
        .order_by(MemoArchiveExport.exported_at)
    )
    return list(exports)


async def _log_view(session: AsyncSession, memo: Memo, user_id: uuid.UUID, zone: tzinfo) -> None:
    """Строка журнала — первое открытие сотрудником в эти сутки отеля; повтор не пишется."""
    now = utc_now()
    last = await session.scalar(
        select(func.max(MemoView.viewed_at)).where(
            MemoView.memo_id == memo.id, MemoView.user_id == user_id
        )
    )
    if last is not None and same_hotel_day(last, now, zone):
        return
    session.add(MemoView(tenant_id=memo.tenant_id, memo_id=memo.id, user_id=user_id, viewed_at=now))
    await session.flush()


async def _views(
    session: AsyncSession, memo_id: uuid.UUID
) -> tuple[list[ViewRead], int, dict[uuid.UUID, datetime]]:
    """Последние `MAX_VIEWS_READ` просмотров по времени, их общее число и первое открытие
    каждого сотрудника (§13.5: «открыл, не отметил»)."""
    latest = await session.scalars(
        select(MemoView)
        .where(MemoView.memo_id == memo_id)
        .order_by(MemoView.viewed_at.desc(), MemoView.id.desc())
        .limit(MAX_VIEWS_READ)
    )
    shown = [ViewRead(user_id=view.user_id, viewed_at=view.viewed_at) for view in latest]
    total = await session.scalar(
        select(func.count()).select_from(MemoView).where(MemoView.memo_id == memo_id)
    )
    first = await session.execute(
        select(MemoView.user_id, func.min(MemoView.viewed_at))
        .where(MemoView.memo_id == memo_id)
        .group_by(MemoView.user_id)
    )
    opened: dict[uuid.UUID, datetime] = {row[0]: row[1] for row in first}
    return shown[::-1], total or 0, opened


async def get_memo(staff: StaffContext, memo_id: uuid.UUID) -> MemoCard:
    """Карточка записи участнику; иначе ERR-MEMO-001. Открытие отправленной — в журнал."""
    zone = (await hotel_config(staff.tenant_id)).tzinfo
    people = await step_people(staff.tenant_id)
    async with session_scope() as session:
        memo, rows, acks = await load_sheet(session, staff, memo_id)
        if memo.sent_at is not None:
            await _log_view(session, memo, staff.user_id, zone)
        view_rows, views_total, opened = await _views(session, memo.id)
        based_on_number = (
            await session.scalar(select(Memo.number).where(Memo.id == memo.based_on_id))
            if memo.based_on_id is not None
            else None
        )
        exports = await _archive_exports(session, memo)
        samples = await signature_samples(session, rows)
        questions = (await load_questions(session, [memo.id]))[memo.id]
        # Файл, не отданный хранилищем, отказывает карточку (ERR-FILES-005, -006) и
        # откатывает строку просмотра: без проверки вложений подпись не показывается.
        attachments = await memo_attachments(session, memo)
        card = open_card(
            memo,
            rows,
            samples,
            based_on_number=based_on_number,
            questions=questions,
            attachments=attachments,
            acks=acks,
            opened=opened,
            revisions=(await revision_rows(session, [memo.id]))[memo.id],
            approvals=(await approval_rows(session, [memo.id]))[memo.id],
            executions=(await execution_rows(session, [memo.id]))[memo.id],
            executors=people,
            replaced_by=(await replaced_by(session, [memo.id])).get(memo.id),
        )
        party = (
            is_signing_party(memo, rows, staff.user_id)
            or await is_revision_assignee(session, memo.id, staff.user_id)
            or await is_executor(session, memo, staff.user_id)
        )
        banquet = await read_banquet(session, staff, memo, zone)
        rejected = (await rejected_numbers(session, [memo.id] if banquet else []))[memo.id]
        closing = await closing_of(session, staff, memo) if memo.form_ciphertext else None
        staged = read_staged(await staged_rows(session, memo.id, staff.user_id))
        task = await _revision_task(session, memo)
        notes = [
            RevisionNoteRead(
                author_id=row.author_id, text=note_text(row), created_at=row.created_at
            )
            for row in await note_rows(session, memo.id)
        ]
    fields = await signed_card(card, await key_histories([card]))
    fields["views"] = view_rows
    fields["views_total"] = views_total
    fields["revision_task"] = task
    fields["revision_notes"] = notes
    fields["staged_files"] = staged
    fields["unapproved_ids"] = [
        row.user_id for row in card.approvals if row.signed_at is None and memo.status in APPROVABLE
    ]
    fields["banquet"] = banquet
    fields["banquet_rejected"] = rejected
    fields["banquet_closed"] = None if closing is None else await read_closed(*closing)
    if not party:  # видит записку только как ознакомляемый
        fields.update(_HIDDEN_FROM_ACKNOWLEDGER)
        # «Что исправить» — переписка доработки, как вопросы (spec 0095 §5); кто правил и по
        # чьему поручению — часть записки, их видно.
        fields["revisions"] = [
            revision.model_copy(update={"note": None})
            for revision in cast("list[MemoRevisionRead]", fields["revisions"])
        ]
        fields["acknowledgements"] = [
            row
            for row in cast("list[AcknowledgementRead]", fields["acknowledgements"])
            if row.user_id == staff.user_id
        ]
    return MemoCard.model_validate(
        {
            **fields,
            # Число записок и сумма файла — хранителю, участнику их нет.
            "archive_exports": [
                ArchiveExportRead.model_validate(export.model_dump(include=_EXPORT_FIELDS))
                for export in await read_exports(exports)
            ],
        }
    )


async def _revision_task(session: AsyncSession, memo: Memo) -> RevisionTaskRead | None:
    """Открытая доработка записки (spec 0095 §5) — цепочка с заданиями каждого; нет — None."""
    if memo.status is not MemoStatus.REVISING:
        return None
    assert memo.revision_assigned_by_id is not None and memo.revision_assigned_at is not None
    assert memo.revision_editor_id is not None and memo.revision_locked_at is not None
    return RevisionTaskRead(
        assigned_by_id=memo.revision_assigned_by_id,
        assigned_at=memo.revision_assigned_at,
        steps=[
            RevisionStepRead(
                user_id=row.user_id,
                position=row.position,
                note=step_note(row),
                done_at=row.done_at,
                revision=row.revision,
            )
            for row in await open_assignees(session, memo.id)
        ],
        editor_id=memo.revision_editor_id,
        turn_since=memo.revision_locked_at,
    )


def _assigned(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Мне поручали доработку этой записки — открытую или прошлую (spec 0095 §7)."""
    return exists().where(
        MemoRevisionAssignee.memo_id == Memo.id, MemoRevisionAssignee.user_id == user_id
    )


def _my_approval(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Записку исправили после моей подписи, и утверждающему — мне — её подтвердить (spec 0095
    §5.2); на доработке ждать рано: впереди следующая редакция."""
    return Memo.status.in_(APPROVABLE) & exists().where(
        MemoRevisionApproval.memo_id == Memo.id,
        MemoRevisionApproval.user_id == user_id,
        MemoRevisionApproval.signed_at.is_(None),
    )


def _my_ack(user_id: uuid.UUID, *, open_only: bool) -> ColumnElement[bool]:
    """Записка выдана мне на ознакомление (§13.3); `open_only` — я ещё не отметил."""
    conditions = [MemoAcknowledgement.memo_id == Memo.id, MemoAcknowledgement.user_id == user_id]
    if open_only:
        conditions.append(MemoAcknowledgement.acknowledged_at.is_(None))
    return Memo.status.in_(ACK_ISSUED_STATUSES) & exists().where(*conditions)


async def _execution_shown(
    session: AsyncSession,
    memos: Iterable[Memo],
    sheets: Mapping[uuid.UUID, Collection[MemoSignature]],
    user_id: uuid.UUID,
    people: StepPeople,
) -> set[uuid.UUID]:
    """Записки, чьё исполнение ему видно строкой списка: он участник хода или исполнитель. Кто
    видит записку только как ознакомляемый, исполнения не видит (spec 0117 §9)."""
    ordered = [memo for memo in memos if memo.form_ciphertext is not None]
    shown = {memo.id for memo in ordered if is_signing_party(memo, sheets[memo.id], user_id)}
    rest = [memo.id for memo in ordered if memo.id not in shown]
    if rest:
        shown.update(
            await session.scalars(
                select(Memo.id).where(Memo.id.in_(rest), seen_by_executor(people, user_id))
            )
        )
    return shown


def _box_filter(box: MemoBox, user_id: uuid.UUID, people: StepPeople) -> ColumnElement[bool]:
    """Вкладки по §5: получатель — только этапов, до которых записка дошла (§3.5);
    ознакомляемый — с выдачи списка, в «Ждут меня» — пока не отметил (§13.3); исполнитель
    доработки — с поручения, в «Ждут меня» — пока очередь в цепочке у него (spec 0095 §5);
    утверждающий — ещё и пока не подтвердил правку после своей подписи (§5.2 там же);
    бухгалтерия (`people` — люди шагов исполнения) — на своём открытом шаге (spec 0117 §5)."""
    if box is MemoBox.MINE:
        return Memo.author_id == user_id
    if box is MemoBox.WAITING:
        my_turn = exists().where(
            MemoSignature.memo_id == Memo.id,
            MemoSignature.user_id == user_id,
            MemoSignature.role == SignatureRole.SIGNER,
            MemoSignature.response.is_(None),
            MemoSignature.stage == Memo.current_stage,
        )
        # Поданная объяснительная решения не ждёт (§6): у адресата её в «Ждут меня» нет.
        return or_(
            (Memo.status == MemoStatus.SIGNING) & my_turn,
            (Memo.status == MemoStatus.QUESTION) & (Memo.author_id == user_id),
            _my_ack(user_id, open_only=True),
            (Memo.status == MemoStatus.REVISING) & (Memo.revision_editor_id == user_id),
            _my_approval(user_id),
            awaits_mark(people, user_id),
        )
    reached = exists().where(
        MemoSignature.memo_id == Memo.id,
        MemoSignature.user_id == user_id,
        MemoSignature.role == SignatureRole.SIGNER,
        MemoSignature.stage <= Memo.current_stage,
    )
    return or_(
        Memo.author_id == user_id,
        Memo.sent_at.is_not(None) & or_(Memo.addressee_id == user_id, reached, _assigned(user_id)),
        _my_ack(user_id, open_only=False),
        seen_by_executor(people, user_id),
    )


def visible_to(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Записи, которые сотрудник видит во «Всех» (§5): этим же условием другие выборки модуля
    не открывают больше реестра («Мои поручения», spec 0095 §5.1). Людей исполнения здесь нет:
    поручивший — получатель дошедшего этапа, исполнитель доработки видит запись с поручения, — оба
    видят её и без шага исполнения."""
    return _box_filter(MemoBox.ALL, user_id, {})


async def list_memos(staff: StaffContext, box: MemoBox) -> list[MemoSummary]:
    """Вкладка реестра: «Ждут меня», «Мои» или «Все» — свежие сверху; с получателями
    каждой записи — для поиска по имени участника и «Кому» (§5) — и временем, с которого
    она ждёт (§14.1): по нему кабинет ставит «Ждут меня» старыми сверху."""
    people = await step_people(staff.tenant_id)
    async with session_scope() as session:
        return await box_summaries(session, staff.user_id, box, people)


async def box_summaries(
    session: AsyncSession, user_id: uuid.UUID, box: MemoBox, people: StepPeople
) -> list[MemoSummary]:
    """Строки вкладки сотрудника — одна выборка для реестра и утреннего уведомления (§14.3).
    В «Ждут меня» бухгалтерии записка ждёт с открытия её шага, а не с выдачи ознакомления."""
    memos = list(
        await session.scalars(
            select(Memo).where(_box_filter(box, user_id, people)).order_by(Memo.updated_at.desc())
        )
    )
    sheets: dict[uuid.UUID, list[MemoSignature]] = {memo.id: [] for memo in memos}
    if memos:
        for row in await session.scalars(
            select(MemoSignature).where(
                MemoSignature.memo_id.in_(sheets),
                MemoSignature.role == SignatureRole.SIGNER,
            )
        ):
            sheets[row.memo_id].append(row)
    questions = await load_questions(
        session, [memo.id for memo in memos if memo.status is MemoStatus.QUESTION]
    )
    marks = await execution_rows(
        session, [memo.id for memo in memos if memo.form_ciphertext is not None]
    )
    # Формы нет — записка заведомо не банкетная, запроса она не стоит.
    rejected = await rejected_numbers(
        session, [memo.id for memo in memos if memo.form_ciphertext is not None]
    )
    shown = await _execution_shown(session, memos, sheets, user_id, people)
    mine = own_steps(people, user_id) if box is MemoBox.WAITING else []
    files = await attachment_counts(session, sheets) if memos else {}
    titles = await latest_titles(session, sheets)
    asked = await _open_requests(session, [memo.id for memo in memos if memo.status in APPROVABLE])
    return [
        MemoSummary.model_validate(
            {
                **summary_fields(
                    memo,
                    sheets[memo.id],
                    questions.get(memo.id, ()),
                    marks.get(memo.id, ()),
                    as_executor=memo.execution_step in mine,
                    title=titles.get(memo.id),
                ),
                # Утверждающий ждёт своей кнопки с правки, а не с прихода записки на этап.
                **(
                    {"waiting_since": asked[memo.id][user_id]}
                    if box is MemoBox.WAITING and user_id in asked.get(memo.id, {})
                    else {}
                ),
                "unapproved_ids": list(asked.get(memo.id, {})),
                "attachments_count": files.get(memo.id, 0),
                "banquet_rejected": rejected[memo.id],
                **({} if memo.id in shown else {"execution": None}),
            }
        )
        for memo in memos
    ]


async def _open_requests(
    session: AsyncSession, memo_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[uuid.UUID, datetime]]:
    """Кто из утверждающих и с какого времени не подтвердил правку каждой записки (spec 0095
    §5.2)."""
    found: dict[uuid.UUID, dict[uuid.UUID, datetime]] = {}
    if memo_ids:
        rows = await session.scalars(
            select(MemoRevisionApproval)
            .where(
                MemoRevisionApproval.memo_id.in_(memo_ids),
                MemoRevisionApproval.signed_at.is_(None),
            )
            .order_by(MemoRevisionApproval.requested_at, MemoRevisionApproval.user_id)
        )
        for row in rows:
            found.setdefault(row.memo_id, {})[row.user_id] = row.requested_at
    return found


async def memo_participants(staff: StaffContext, memo_id: uuid.UUID) -> MemoParticipants:
    """Участники записи — только участнику (ERR-MEMO-001); строки просмотра не пишет."""
    async with session_scope() as session:
        memo, rows, acks = await load_sheet(session, staff, memo_id)
        last_asker = await session.scalar(
            select(MemoQuestion.asked_by_id)
            .where(MemoQuestion.memo_id == memo.id)
            .order_by(MemoQuestion.asked_at.desc())
            .limit(1)
        )
        waiting = (
            waiting_rows(rows, memo.current_stage) if memo.status is MemoStatus.SIGNING else []
        )
        return MemoParticipants(
            id=memo.id,
            kind=memo.kind,
            number=memo.number,
            status=memo.status,
            author_id=memo.author_id,
            addressee_id=memo.addressee_id,
            current_stage=memo.current_stage,
            waiting_ids=[row.user_id for row in waiting],
            signed_ids=signed_ids(rows),
            last_asker_id=last_asker,
            ack_waiting_ids=(
                [row.user_id for row in acks if row.acknowledged_at is None]
                if acks_issued(memo)
                else []
            ),
            revision_assigned_by_id=memo.revision_assigned_by_id,
            revision_assignee_ids=[row.user_id for row in await open_assignees(session, memo.id)],
            approver_ids=(
                [row.user_id for row in await open_approvals(session, memo.id)]
                if memo.status in APPROVABLE
                else []
            ),
            template_key=memo.template_key,
            executor_ids=(
                list((await step_people(staff.tenant_id)).get(memo.execution_step, ()))
                if memo.execution_step is not None
                else []
            ),
        )
