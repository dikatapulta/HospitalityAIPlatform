"""Срок хранения записей (spec 0077 §8) — шаг прохода `channels/common/retention.py`.

Черновик и отозванный неотправленный — по своему `updated_at` и границе текстов
(`MESSAGES_RETENTION_DAYS`, 90 дней). Файл, приложенный к редакции и не сданный (spec 0095 §5.2), —
когда записка закрыта или вышла та же граница. Отправленная запись — `memo_retention_days`
отеля от `sent_at`; каскадом уходят лист подписей и просмотры, а мероприятие банкета —
с последней своей запиской. Файлы вложений (§5.2)
удаляются раньше строки записи: не удалился хотя бы один — запись доживёт до следующего
прохода целиком, файл без строки не останется. Требование — тем же
сроком от создания, но не раньше последней объяснительной по нему: иначе поданная
потеряла бы «по требованию» и срок. Фото требования удаляется до строки (канон
`files.delete_expired_files`: сначала файл, потом строка) — не удалилось, строка
доживёт до следующего прохода. Действующий образец ушедшего из отеля (учётка отключена или
стёрта, членство отозвано) проход гасит (sec#46), а погашенный, на который больше не
ссылается ни один лист, удаляется тем же проходом. Строка журнала выгрузок архива —
тем же сроком отеля от выгрузки (spec 0088 §5). Конфиг отеля не читается (не
задан, дрейф) — удаляются только черновики: срок отправленных неизвестен, и короче
него не стираем.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import ColumnElement, delete, exists, or_, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.attachments import delete_file_quietly
from hospitality.modules.memos.banquet_models import MemoBanquet, MemoBanquetMemo
from hospitality.modules.memos.demands import delete_photo_quietly
from hospitality.modules.memos.models import (
    Memo,
    MemoArchiveExport,
    MemoAttachment,
    MemoDemand,
    MemoSignature,
    MemoSignatureSample,
    MemoStatus,
)
from hospitality.modules.memos.samples import revoke_departed_samples
from hospitality.modules.memos.service import hotel_config
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)


def _unreferenced_demand() -> ColumnElement[bool]:
    return ~exists().where(Memo.demand_id == MemoDemand.id)


async def delete_expired_memos(*, drafts_before: datetime) -> int:
    """Удалить истёкшие записи текущего отеля; вернуть число удалённых записей."""
    try:
        retention_days: int | None = (await hotel_config(current_tenant_id())).memo_retention_days
    except AppError as exc:
        logger.warning("memo_retention_config_unavailable", error_code=exc.code)
        retention_days = None
    expired = Memo.sent_at.is_(None) & (Memo.updated_at < drafts_before)
    sent_before = None
    if retention_days is not None:
        sent_before = utc_now() - timedelta(days=retention_days)
        expired = expired | (Memo.sent_at < sent_before)
    expired_demands: list[tuple[uuid.UUID, uuid.UUID]] = []
    async with session_scope() as session:
        doomed = await _without_attachment_files(session, expired)
        deleted = (
            cast(
                "CursorResult[Any]", await session.execute(delete(Memo).where(Memo.id.in_(doomed)))
            ).rowcount
            or 0
        )
        # Мероприятие банкета живёт столько же, сколько последняя из его записок (spec 0117 §7).
        await session.execute(
            delete(MemoBanquet).where(~exists().where(MemoBanquetMemo.banquet_id == MemoBanquet.id))
        )
        if sent_before is not None:
            await session.execute(
                delete(MemoArchiveExport).where(MemoArchiveExport.exported_at < sent_before)
            )
            rows = await session.execute(
                select(MemoDemand.id, MemoDemand.file_id).where(
                    MemoDemand.created_at < sent_before, _unreferenced_demand()
                )
            )
            expired_demands = [(demand_id, file_id) for demand_id, file_id in rows]
        await _drop_staged_files(session, drafts_before)
        departed = await revoke_departed_samples(session)
        await session.execute(
            delete(MemoSignatureSample).where(
                MemoSignatureSample.revoked_at.is_not(None),
                ~exists().where(MemoSignature.sample_id == MemoSignatureSample.id),
            )
        )
    if departed:
        logger.info("memo_signature_samples_departed_revoked", revoked=departed)
    for demand_id, file_id in expired_demands:
        if not await delete_photo_quietly(file_id):
            continue
        async with session_scope() as session:
            await session.execute(
                delete(MemoDemand).where(MemoDemand.id == demand_id, _unreferenced_demand())
            )
    return deleted


async def _without_attachment_files(
    session: AsyncSession, expired: ColumnElement[bool]
) -> list[uuid.UUID]:
    """Истёкшие записи под блокировкой, их файлы вложений — до строк; вернуть записи, чьи
    файлы удалены все. Не удалился хоть один — запись ждёт следующего прохода целиком.

    Блокировка держит прикрепление (`attachments.attach_file` ждёт строку записи): файл,
    прикреплённый к истёкшему черновику во время прохода, не останется без записи."""
    memo_ids = list(await session.scalars(select(Memo.id).where(expired).with_for_update()))
    kept: set[uuid.UUID] = set()
    # Все файлы записи: каждой редакции и приложенные к ещё не сданной.
    files = select(MemoAttachment).where(MemoAttachment.memo_id.in_(memo_ids))
    for row in await session.scalars(files):
        if not await delete_file_quietly(row.file_id):
            kept.add(row.memo_id)
    return [memo_id for memo_id in memo_ids if memo_id not in kept]


async def _drop_staged_files(session: AsyncSession, drafts_before: datetime) -> None:
    """Приложенные и не сданные файлы: править записку больше некому (закрыта) или правка брошена.
    Файл — до строки: не удалился — строка доживёт до следующего прохода."""
    open_memos = select(Memo.id).where(
        Memo.status.in_((MemoStatus.SIGNING, MemoStatus.QUESTION, MemoStatus.REVISING))
    )
    abandoned = await session.scalars(
        select(MemoAttachment)
        .where(
            MemoAttachment.staged_by_id.is_not(None),
            or_(
                MemoAttachment.memo_id.not_in(open_memos),
                MemoAttachment.created_at < drafts_before,
            ),
        )
        .with_for_update(skip_locked=True)
    )
    for row in list(abandoned):
        if await delete_file_quietly(row.file_id):
            await session.delete(row)
