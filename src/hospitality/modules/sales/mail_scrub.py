"""Обезличивание писем «Продаж» (spec 0108 §5) — общее для срока ленты запроса
(`scrub.scrub_inquiries`), срока вложений и «Входящих» (`mail_retention.py`) и «Стереть данные
человека» (`erasure.py`).

Обезличить письмо — убрать тему, текст, адреса и имена вложений и удалить файлы. Остаются
направление, время, исход доставки и `Message-ID` с цепочкой — ключ повтора: без него следующее
чтение ящика вернуло бы письмо с именем заново. Файл — раньше строки (канон
`files.delete_expired_files`): не удалился — ссылка остаётся «stored», и следующий проход
повторит. Все функции — в сессии и `tenant_context` вызывающего; повтор ничего не меняет (P-8).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.mail_models import AttachmentState, SalesMessage
from hospitality.platform.files import ERR_FILE_NOT_FOUND, delete_file
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


def has_stored_files() -> ColumnElement[bool]:
    return SalesMessage.attachments.contains([{"state": AttachmentState.STORED.value}])


async def _delete_quietly(file_id: uuid.UUID) -> bool:
    """Удалить файл вложения; вернуть, удалён ли (или его уже нет). Не удалился — WARNING,
    следующий проход повторит (канон `memos.attachments.delete_file_quietly`)."""
    try:
        await delete_file(file_id)
    except AppError as exc:
        if exc.code == ERR_FILE_NOT_FOUND:
            return True
        logger.warning(
            "sales.mail_attachment_delete_failed", file_id=str(file_id), error_code=exc.code
        )
        return False
    except Exception:
        logger.warning("sales.mail_attachment_delete_failed", file_id=str(file_id), exc_info=True)
        return False
    return True


async def without_files(
    attachments: list[dict[str, Any]], *, forget_names: bool
) -> tuple[list[dict[str, Any]], int, bool]:
    """Вложения после удаления файлов: новый список, сколько файлов удалено, все ли ушли."""
    entries: list[dict[str, Any]] = []
    deleted, complete = 0, True
    for item in attachments:
        entry = dict(item)
        if entry.get("file_id") and entry.get("state") == AttachmentState.STORED.value:
            if await _delete_quietly(uuid.UUID(entry["file_id"])):
                entry.update(file_id=None, state=AttachmentState.DELETED.value)
                deleted += 1
            else:
                complete = False
        if forget_names:
            entry["name"] = None
        entries.append(entry)
    return entries, deleted, complete


async def drop_attachments(session: AsyncSession, due: ColumnElement[bool]) -> int:
    """Файлы вложений писем под условием `due` — удалить, имена остаются до обезличивания
    письма. Вернуть число удалённых файлов."""
    rows = (
        await session.execute(
            select(SalesMessage.id, SalesMessage.attachments)
            .where(due, has_stored_files())
            .with_for_update()
        )
    ).all()
    total = 0
    for row in rows:
        entries, deleted, _ = await without_files(row.attachments, forget_names=False)
        total += deleted
        await session.execute(
            update(SalesMessage).where(SalesMessage.id == row.id).values(attachments=entries)
        )
    return total


async def scrub_messages(
    session: AsyncSession,
    message_ids: Collection[uuid.UUID] | Select[uuid.UUID],
    now: datetime,
) -> int:
    """Письма: тема, текст, адреса и имена вложений — прочь, файлы — удалить. Вернуть число
    обезличенных писем (уже обезличенные не считаются)."""
    if not isinstance(message_ids, Select):
        if not message_ids:
            return 0
        message_ids = list(message_ids)
    rows = (
        await session.execute(
            select(SalesMessage.id, SalesMessage.attachments)
            .where(SalesMessage.id.in_(message_ids), SalesMessage.anonymized_at.is_(None))
            .with_for_update()
        )
    ).all()
    for row in rows:
        entries, _, _ = await without_files(row.attachments, forget_names=True)
        await session.execute(
            update(SalesMessage)
            .where(SalesMessage.id == row.id)
            .values(
                subject_ciphertext=None,
                body_ciphertext=None,
                from_address=None,
                to_addresses=[],
                cc_addresses=[],
                attachments=entries,
                anonymized_at=now,
            )
        )
    return len(rows)


def messages_of_inquiries(inquiry_ids: Collection[uuid.UUID]) -> Select[uuid.UUID]:
    return select(SalesMessage.id).where(SalesMessage.inquiry_id.in_(list(inquiry_ids)))
