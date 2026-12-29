"""Сроки хранения переписки «Продаж» (spec 0108 §5) — часть шага `retention.py`.

- **Письма запроса** обезличиваются с лентой запроса (`scrub.scrub_inquiries` →
  `mail_scrub.scrub_messages`).
- **Вложения** закрытого запроса — через `attachment_retention_days` после закрытия: файл
  удаляется, в ленте — «Вложение удалено по сроку хранения». Письмо остаётся текстом.
- **«Входящие без запроса»**: не разобранное — через `inbox_retention_days` от получения,
  «Не запрос» — через `DISMISSED_RETENTION_DAYS` от отметки; письмо удаляется целиком.

Файл не удалился (хранилище не ответило) — ссылка остаётся, следующий проход повторит.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final, NamedTuple

from sqlalchemy import and_, delete, or_, select

from hospitality.modules.sales.mail_models import SalesMessage
from hospitality.modules.sales.mail_scrub import drop_attachments, without_files
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.scrub import inquiry_closed_at
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import session_scope

# «Не запрос» — письмо, которое отдел счёл не своим: месяц, чтобы ошибку заметили (§5).
DISMISSED_RETENTION_DAYS: Final = 30
_BATCH: Final = 200


class MailRetention(NamedTuple):
    messages_deleted: int
    attachments_deleted: int


async def enforce_mail_retention(now: datetime, rules: SalesConfig) -> MailRetention:
    """Вложения закрытых запросов, «Входящие» и «Не запрос» по своим срокам."""
    closed_before = now - timedelta(days=rules.attachment_retention_days)
    closed = select(SalesInquiry.id).where(
        SalesInquiry.status.in_(FINAL_STATUSES), inquiry_closed_at() < closed_before
    )
    async with session_scope() as session:
        attachments = await drop_attachments(session, SalesMessage.inquiry_id.in_(closed))
    async with session_scope() as session:
        # Обезличенное письмо, чей файл не удалился в прошлый раз (хранилище не ответило).
        attachments += await drop_attachments(session, SalesMessage.anonymized_at.is_not(None))
    expired = and_(
        SalesMessage.inquiry_id.is_(None),
        or_(
            and_(
                SalesMessage.dismissed_at.is_(None),
                SalesMessage.occurred_at < now - timedelta(days=rules.inbox_retention_days),
            ),
            SalesMessage.dismissed_at < now - timedelta(days=DISMISSED_RETENTION_DAYS),
        ),
    )
    messages = 0
    while True:
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(SalesMessage.id, SalesMessage.attachments)
                    .where(expired)
                    .limit(_BATCH)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            gone = []
            for row in rows:
                _, deleted, complete = await without_files(row.attachments, forget_names=False)
                attachments += deleted
                if complete:
                    gone.append(row.id)
            if gone:
                await session.execute(delete(SalesMessage).where(SalesMessage.id.in_(gone)))
            messages += len(gone)
        if len(rows) < _BATCH or len(gone) < len(rows):
            return MailRetention(messages, attachments)
