"""Чтение записок для файла архива — месяца или выгрузки за период (spec 0088 §4, §3.1).

Только `archive.py` и `selection.py` зовут его — после проверки хранителя и
подтверждения: функции, отдающей записки без этих шагов, модуль наружу не экспортирует.
Что попадает в файл, задаёт `ArchiveScope`: месяц — все завершённые в нём, выгрузка —
завершённые за даты отеля и под отбор.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import archived_at
from hospitality.modules.memos.approvals import approval_rows
from hospitality.modules.memos.attachments import attachment_rows, read_attachments
from hospitality.modules.memos.cards import (
    OpenedCard,
    key_histories,
    open_card,
    signature_samples,
    signed_card,
)
from hospitality.modules.memos.editions import revision_rows
from hospitality.modules.memos.evidence import key_records, memo_evidence
from hospitality.modules.memos.execution_state import execution_rows
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoAttachment,
    MemoKind,
    MemoSignature,
    MemoStatus,
)
from hospitality.modules.memos.replacing import replaced_by
from hospitality.modules.memos.schemas import ArchivedMemo, MonthArchive, UnfinishedMemo
from hospitality.modules.memos.selection_schemas import ArchiveSelection
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

UNFINISHED_STATUSES: tuple[MemoStatus, ...] = (
    MemoStatus.SIGNING,
    MemoStatus.QUESTION,
    MemoStatus.REVISING,
)


@dataclass(frozen=True)
class ArchiveScope:
    """Что собирается в файл: полуинтервал UTC `[start, end)`, условия на записки файла
    (`completed`) и на номера «не завершены» (`unfinished`). `month` — месяц строки журнала;
    у выгрузки — месяц её первой даты, а сама она — `selection`."""

    month: date
    start: datetime
    end: datetime
    completed: ColumnElement[bool]
    unfinished: ColumnElement[bool]
    selection: ArchiveSelection | None = None


def completed_in(start: datetime, end: datetime) -> ColumnElement[bool]:
    """Записки, завершённые в `[start, end)` — то же правило, что `access.archived_at`."""
    return (
        (Memo.kind == MemoKind.MEMO)
        & Memo.sent_at.is_not(None)
        & or_(
            (Memo.decided_at >= start) & (Memo.decided_at < end),
            (Memo.withdrawn_at >= start) & (Memo.withdrawn_at < end),
            (Memo.status == MemoStatus.ISSUED) & (Memo.sent_at >= start) & (Memo.sent_at < end),
        )
    )


async def read_archive(scope: ArchiveScope) -> tuple[MonthArchive, dict[uuid.UUID, uuid.UUID]]:
    """Завершённые записки и номера незавершённых (§4); порядок — по отправке.
    Вторым — файлы их вложений, всех редакций (spec 0095 §5.2): id вложения → id файла для
    читателя сборщика."""
    async with session_scope() as session:
        memos = list(
            await session.scalars(
                select(Memo).where(scope.completed).order_by(Memo.sent_at, Memo.id)
            )
        )
        attached = await attachment_rows(session, (memo.id for memo in memos))
        cards = await _open_cards(session, memos, attached)
        unfinished = [
            UnfinishedMemo.model_validate({"number": number, "status": status, "sent_at": sent_at})
            for number, status, sent_at in await session.execute(
                select(Memo.number, Memo.status, Memo.sent_at)
                .where(scope.unfinished)
                .order_by(Memo.sent_at, Memo.id)
            )
        ]
    keys = await key_histories(cards)
    records = await key_records(cards)
    archived = [
        ArchivedMemo.model_validate(
            {
                **await signed_card(card, keys),
                "views": [],
                "completed_at": archived_at(card.memo),
                "evidence": memo_evidence(card, keys, records),
            }
        )
        for card in cards
    ]
    files = {row.id: row.file_id for rows in attached.values() for row in rows}
    archive = MonthArchive(
        month=scope.month, memos=archived, unfinished=unfinished, selection=scope.selection
    )
    return archive, files


async def _open_cards(
    session: AsyncSession,
    memos: Iterable[Memo],
    attached: dict[uuid.UUID, list[MemoAttachment]],
) -> list[OpenedCard]:
    """Расшифрованные записки с листами — запросами на файл, а не на записку."""
    by_id = {memo.id: memo for memo in memos}
    sheets: defaultdict[uuid.UUID, list[MemoSignature]] = defaultdict(list)
    for row in await session.scalars(
        select(MemoSignature)
        .where(MemoSignature.memo_id.in_(by_id))
        .order_by(
            MemoSignature.stage.asc().nulls_first(), MemoSignature.created_at, MemoSignature.id
        )
    ):
        sheets[row.memo_id].append(row)
    acks: defaultdict[uuid.UUID, list[MemoAcknowledgement]] = defaultdict(list)
    for ack in await session.scalars(
        select(MemoAcknowledgement)
        .where(MemoAcknowledgement.memo_id.in_(by_id))
        .order_by(MemoAcknowledgement.user_id)
    ):
        acks[ack.memo_id].append(ack)
    based_on = {memo.based_on_id for memo in by_id.values() if memo.based_on_id is not None}
    numbers = {
        memo_id: number
        for memo_id, number in await session.execute(
            select(Memo.id, Memo.number).where(Memo.id.in_(based_on))
        )
    }
    replacements = await replaced_by(session, by_id)
    samples = await signature_samples(session, (row for rows in sheets.values() for row in rows))
    revisions = await revision_rows(session, by_id)
    approvals = await approval_rows(session, by_id)
    executions = await execution_rows(session, by_id)
    cards: list[OpenedCard] = []
    for memo in by_id.values():
        based_on_number = numbers.get(memo.based_on_id) if memo.based_on_id else None
        try:
            # Вопросов в архиве нет: переписка — рядом с запиской, не её часть (#1280).
            # Вложения — по одному файлу в памяти; сами файлы в zip кладёт сборщик (spec 0088 §4).
            card = open_card(
                memo,
                sheets[memo.id],
                samples,
                based_on_number=based_on_number,
                acks=acks[memo.id],
                attachments=await read_attachments(attached[memo.id]),
                revisions=revisions[memo.id],
                approvals=approvals[memo.id],
                executions=executions[memo.id],
                replaced_by=replacements.get(memo.id),
            )
        except AppError:
            # Нечитаемая запись или её вложение отказывает весь файл (ERR-FILES-005, -006)
            # — назвать, какая.
            logger.warning("memo_archive_unreadable", memo_id=str(memo.id))
            raise
        cards.append(card)
    return cards
