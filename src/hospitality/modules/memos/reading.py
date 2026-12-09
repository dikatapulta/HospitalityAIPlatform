"""Карточка и реестр записей (spec 0077 §5): только участнику, тексты расшифрованы.

Карточку собирает `cards.py`: каждое доказательство проверено против нынешнего
содержимого — текст, правленый в базе мимо приложения, даёт `mismatch` у подписей
ключом и `content_intact = False`. Открытие отправленной записи пишет строку журнала
просмотров; выгрузки архива с этой запиской карточка называет (spec 0088 §5).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Final

from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import archived_at, load_visible
from hospitality.modules.memos.attachments import memo_attachments
from hospitality.modules.memos.cards import (
    key_histories,
    load_questions,
    open_card,
    signature_samples,
    signed_card,
    summary_fields,
)
from hospitality.modules.memos.exports import read_exports
from hospitality.modules.memos.models import (
    Memo,
    MemoArchiveExport,
    MemoQuestion,
    MemoSignature,
    MemoStatus,
    MemoView,
    SignatureRole,
)
from hospitality.modules.memos.route import waiting_rows
from hospitality.modules.memos.schemas import (
    ArchiveExportRead,
    MemoBox,
    MemoCard,
    MemoParticipants,
    MemoSummary,
    ViewRead,
)
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

_EXPORT_FIELDS: Final = set(ArchiveExportRead.model_fields)


async def _archive_exports(session: AsyncSession, memo: Memo) -> list[MemoArchiveExport]:
    """Выгрузки архива месяца, в котором записка завершена (spec 0088 §5)."""
    completed_at = archived_at(memo)
    if completed_at is None:
        return []
    exports = await session.scalars(
        select(MemoArchiveExport)
        .where(
            MemoArchiveExport.period_start <= completed_at,
            MemoArchiveExport.period_end > completed_at,
        )
        .order_by(MemoArchiveExport.exported_at)
    )
    return list(exports)


async def get_memo(staff: StaffContext, memo_id: uuid.UUID) -> MemoCard:
    """Карточка записи участнику; иначе ERR-MEMO-001. Открытие отправленной — в журнал."""
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id)
        if memo.sent_at is not None:
            session.add(MemoView(tenant_id=memo.tenant_id, memo_id=memo.id, user_id=staff.user_id))
            await session.flush()
        views = await session.scalars(
            select(MemoView).where(MemoView.memo_id == memo.id).order_by(MemoView.viewed_at)
        )
        view_rows = [ViewRead(user_id=view.user_id, viewed_at=view.viewed_at) for view in views]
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
        )
    fields = await signed_card(card, await key_histories([card]))
    return MemoCard.model_validate(
        {
            **fields,
            "views": view_rows,
            # Число записок и сумма файла — хранителю, участнику их нет.
            "archive_exports": [
                ArchiveExportRead.model_validate(export.model_dump(include=_EXPORT_FIELDS))
                for export in await read_exports(exports)
            ],
        }
    )


def _box_filter(box: MemoBox, user_id: uuid.UUID) -> ColumnElement[bool]:
    """Вкладки по §5: получатель — только этапов, до которых записка дошла (§3.5)."""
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
        )
    reached = exists().where(
        MemoSignature.memo_id == Memo.id,
        MemoSignature.user_id == user_id,
        MemoSignature.role == SignatureRole.SIGNER,
        MemoSignature.stage <= Memo.current_stage,
    )
    return or_(
        Memo.author_id == user_id,
        Memo.sent_at.is_not(None) & or_(Memo.addressee_id == user_id, reached),
    )


async def list_memos(staff: StaffContext, box: MemoBox) -> list[MemoSummary]:
    """Вкладка реестра: «Ждут меня», «Мои» или «Все» — свежие сверху; с получателями
    каждой записи — для поиска по имени участника и «Кому» (§5) — и временем, с которого
    она ждёт (§14.1): по нему кабинет ставит «Ждут меня» старыми сверху."""
    async with session_scope() as session:
        memos = list(
            await session.scalars(
                select(Memo).where(_box_filter(box, staff.user_id)).order_by(Memo.updated_at.desc())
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
        return [
            MemoSummary.model_validate(
                summary_fields(memo, sheets[memo.id], questions.get(memo.id, ()))
            )
            for memo in memos
        ]


async def memo_participants(staff: StaffContext, memo_id: uuid.UUID) -> MemoParticipants:
    """Участники записи — только участнику (ERR-MEMO-001); строки просмотра не пишет."""
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id)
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
            status=memo.status,
            author_id=memo.author_id,
            addressee_id=memo.addressee_id,
            current_stage=memo.current_stage,
            waiting_ids=[row.user_id for row in waiting],
            last_asker_id=last_asker,
        )
