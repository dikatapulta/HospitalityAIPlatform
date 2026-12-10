"""Архив служебных записок за месяц — файл хранителя (spec 0088 §3–§5, #1214).

Единственное чтение записок не участником. Оно устроено так, что без следа не
случается: `complete_archive` сам проверяет хранителя, принимает подтверждение
(`staff_confirm`, предмет — отель и месяц), читает месяц, отдаёт его сборщику кабинета
(`build`), считает SHA-256 собранного файла и пишет строку журнала — и только потом
возвращает файл. Функции, отдающей записки месяца без этих шагов, модуль не экспортирует.

Хранитель — назначенный сотрудник или суперадмин отеля, хранитель по умолчанию (#1358).
Скачивание суперадмином — та же строка журнала и в той же транзакции `SuperadminActed`
основателю; пуш менеджерам отеля шлёт кабинет по `ArchiveFile.by_superadmin`.

Месяц — календарный, по поясу отеля; предлагаются закончившиеся, от первой хранимой
отправленной записки. Записка относится к месяцу завершения — решения, отзыва после
отправки или отправки без подписантов на ознакомление (`access.archived_at`). Лист
ознакомления (spec 0077 §13.6) — на состояние дня скачивания. Объяснительных, требований,
черновиков и просмотров в архиве нет. Флаг раздела `memos_enabled` проверяет кабинет, как
у остального модуля. Каждая записка несёт доказательства подписей и отметок для проверки
без программы (§4.1, `evidence.py`).

Файлы вложений (spec 0077 §5.2) сборщик берёт у модуля по одному читателем месяца
(`AttachmentReader`): только вложения прочитанных записок, по id из `MonthArchive`, — в памяти
`zip` и один файл, а не все вложения месяца (§4).

Файл живёт в памяти процесса: на сервере и в резервных копиях его нет (§5). В логах —
id, месяц и число записок, без номеров и текстов.
"""

from __future__ import annotations

import hashlib
import uuid
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    archive_forbidden,
    archived_at,
    invalid_input,
    not_found,
)
from hospitality.modules.memos.attachments import (
    attachment_file,
    attachment_rows,
    read_attachments,
)
from hospitality.modules.memos.cards import (
    OpenedCard,
    key_histories,
    open_card,
    signature_samples,
    signed_card,
)
from hospitality.modules.memos.codec import archive_subject, seal_export_proof
from hospitality.modules.memos.evidence import key_records, memo_evidence
from hospitality.modules.memos.exports import read_exports
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoArchiveExport,
    MemoAttachment,
    MemoKind,
    MemoSignature,
    MemoStatus,
)
from hospitality.modules.memos.schemas import (
    ArchivedMemo,
    ArchiveExportDetail,
    ArchiveFile,
    ArchiveMonth,
    MonthArchive,
    PasskeyAnswer,
    PasswordAnswer,
    UnfinishedMemo,
)
from hospitality.modules.memos.service import hotel_config
from hospitality.modules.memos.signing import confirm_answer
from hospitality.platform.events import SuperadminActed, SuperadminActionKind
from hospitality.platform.staff_confirm import ConfirmationRequest, begin_confirmation
from hospitality.platform.staff_memo_archive import MemoArchiveAccess, memo_archive_access
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Байты вложения прочитанного месяца по `MemoAttachmentRead.id`; чужое id — ERR-MEMO-001.
AttachmentReader = Callable[[uuid.UUID], Awaitable[bytes]]
# Сборщик файла из прочитанного месяца — кабинет (разметка листа и имена людей — его).
ArchiveBuilder = Callable[[MonthArchive, AttachmentReader], Awaitable[bytes]]


@dataclass(frozen=True)
class _Period:
    """Месяц отеля: первое число и полуинтервал UTC `[start, end)`."""

    month: date
    start: datetime
    end: datetime


async def is_archive_keeper(staff: StaffContext) -> bool:
    """Показывать ли вкладку «Архив»: действующий хранитель или суперадмин отеля (#1358)."""
    return await memo_archive_access(staff.user_id, staff.tenant_id) is not None


async def _require_keeper(staff: StaffContext) -> MemoArchiveAccess:
    access = await memo_archive_access(staff.user_id, staff.tenant_id)
    if access is None:
        logger.warning("memo_archive_denied", user_id=str(staff.user_id))
        raise archive_forbidden()
    return access


def _next_month(month: date) -> date:
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


def _midnight(month: date, zone: tzinfo) -> datetime:
    return datetime(month.year, month.month, 1, tzinfo=zone).astimezone(UTC)


async def _finished_periods(session: AsyncSession, zone: tzinfo) -> list[_Period]:
    """Закончившиеся месяцы по порядку — от месяца первой хранимой отправленной записки."""
    first = await session.scalar(select(func.min(Memo.sent_at)).where(Memo.kind == MemoKind.MEMO))
    if first is None:
        return []
    now = utc_now()
    month = first.astimezone(zone).date().replace(day=1)
    periods: list[_Period] = []
    while (end := _midnight(_next_month(month), zone)) <= now:
        periods.append(_Period(month=month, start=_midnight(month, zone), end=end))
        month = _next_month(month)
    return periods


async def _finished_period(session: AsyncSession, zone: tzinfo, month: date) -> _Period:
    for period in await _finished_periods(session, zone):
        if period.month == month:
            return period
    raise invalid_input("month", "not_in_archive")


def _completed_in(start: datetime, end: datetime) -> ColumnElement[bool]:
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


async def list_archive_months(staff: StaffContext) -> list[ArchiveMonth]:
    """Вкладка «Архив» хранителя: закончившиеся месяцы, новые сверху, с выгрузками."""
    await _require_keeper(staff)
    zone = (await hotel_config(staff.tenant_id)).tzinfo
    async with session_scope() as session:
        periods = await _finished_periods(session, zone)
        if not periods:
            return []
        completed = await session.execute(
            # У `issued` решения и отзыва нет — завершена отправкой (§13.6).
            select(func.coalesce(Memo.decided_at, Memo.withdrawn_at, Memo.sent_at)).where(
                _completed_in(periods[0].start, periods[-1].end)
            )
        )
        starts = [period.start for period in periods]
        counts = Counter(bisect_right(starts, moment) - 1 for (moment,) in completed)
        rows = list(
            await session.scalars(select(MemoArchiveExport).order_by(MemoArchiveExport.exported_at))
        )
    exports: defaultdict[date, list[ArchiveExportDetail]] = defaultdict(list)
    for export in await read_exports(rows):
        exports[export.month].append(export)
    months = [
        ArchiveMonth(month=period.month, memo_count=counts[index], exports=exports[period.month])
        for index, period in enumerate(periods)
    ]
    return months[::-1]


async def begin_archive(staff: StaffContext, month: date) -> ConfirmationRequest:
    """Открыть окно подтверждения скачивания: хранитель и закончившийся месяц — до вызова.

    Не хранителю — ERR-AUTH-003; месяц не закончился или записок тогда ещё не было —
    ERR-PLATFORM-002 (`not_in_archive`)."""
    await _require_keeper(staff)
    zone = (await hotel_config(staff.tenant_id)).tzinfo
    async with session_scope() as session:
        await _finished_period(session, zone, month)
    return await begin_confirmation(staff, archive_subject(staff.tenant_id, month))


async def complete_archive(
    staff: StaffContext,
    month: date,
    answer: PasskeyAnswer | PasswordAnswer,
    build: ArchiveBuilder,
) -> ArchiveFile:
    """Принять подтверждение, собрать файл месяца и записать выгрузку в журнал (§5).

    Отказ подтверждения — ERR-AUTH-017 (бюджет пароля — ERR-AUTH-006). Не собрался файл
    или не записалась строка — файла нет; подтверждение при этом израсходовано.
    Суперадмин — ещё и `SuperadminActed` основателю в транзакции строки (#1358)."""
    access = await _require_keeper(staff)
    zone = (await hotel_config(staff.tenant_id)).tzinfo
    async with session_scope() as session:
        period = await _finished_period(session, zone, month)
    proof = await confirm_answer(staff, archive_subject(staff.tenant_id, month), answer)
    archive, files = await _read_month(period)

    async def read(attachment_id: uuid.UUID) -> bytes:
        file_id = files.get(attachment_id)
        if file_id is None:
            raise not_found()
        return (await attachment_file(attachment_id, file_id)).data

    content = await build(archive, read)
    row = MemoArchiveExport(
        id=uuid.uuid4(),
        tenant_id=staff.tenant_id,
        user_id=staff.user_id,
        month=period.month,
        period_start=period.start,
        period_end=period.end,
        memo_count=len(archive.memos),
        sha256=hashlib.sha256(content).hexdigest(),
        exported_at=utc_now(),
    )
    row.proof_ciphertext = seal_export_proof(row, proof)
    by_superadmin = access is MemoArchiveAccess.SUPERADMIN
    async with session_scope() as session:
        session.add(row)
        if by_superadmin:
            await publish(
                session,
                SuperadminActed(
                    kind=SuperadminActionKind.MEMO_ARCHIVE_EXPORTED,
                    occurred_at=row.exported_at,
                    actor_user_id=staff.user_id,
                ),
            )
    logger.info(
        "memo_archive_exported",
        export_id=str(row.id),
        user_id=str(staff.user_id),
        month=period.month.isoformat(),
        memos=row.memo_count,
        attachments=len(files),
        unfinished=len(archive.unfinished),
        method=proof.method.value,
        access=access.value,
    )
    return ArchiveFile(
        content=content,
        sha256=row.sha256,
        memo_count=row.memo_count,
        export_id=row.id,
        by_superadmin=by_superadmin,
    )


async def _read_month(period: _Period) -> tuple[MonthArchive, dict[uuid.UUID, uuid.UUID]]:
    """Завершённые записки месяца и номера незавершённых (§4); порядок — по отправке.
    Вторым — файлы их вложений: id вложения → id файла для читателя сборщика."""
    async with session_scope() as session:
        memos = list(
            await session.scalars(
                select(Memo)
                .where(_completed_in(period.start, period.end))
                .order_by(Memo.sent_at, Memo.id)
            )
        )
        attached = await attachment_rows(session, (memo.id for memo in memos))
        cards = await _open_cards(session, memos, attached)
        unfinished = [
            UnfinishedMemo.model_validate({"number": number, "status": status, "sent_at": sent_at})
            for number, status, sent_at in await session.execute(
                select(Memo.number, Memo.status, Memo.sent_at)
                .where(
                    Memo.kind == MemoKind.MEMO,
                    Memo.sent_at < period.end,
                    Memo.status.in_((MemoStatus.SIGNING, MemoStatus.QUESTION)),
                )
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
    return MonthArchive(month=period.month, memos=archived, unfinished=unfinished), files


async def _open_cards(
    session: AsyncSession,
    memos: Iterable[Memo],
    attached: dict[uuid.UUID, list[MemoAttachment]],
) -> list[OpenedCard]:
    """Расшифрованные записки месяца с листами — запросами на месяц, а не на записку."""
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
    samples = await signature_samples(session, (row for rows in sheets.values() for row in rows))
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
            )
        except AppError:
            # Нечитаемая запись или её вложение отказывает весь месяц (ERR-FILES-005, -006)
            # — назвать, какая.
            logger.warning("memo_archive_unreadable", memo_id=str(memo.id))
            raise
        cards.append(card)
    return cards
