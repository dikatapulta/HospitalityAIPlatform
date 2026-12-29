"""Смена статуса запроса с записью в журнал — строка ленты «В работе → Ждём клиента» (Н-4).

У запроса хранится только нынешний статус, поэтому всякий, кто его меняет, — смена рукой
(`lifecycle.py`), передача в бронирование (`grouping.py`), объединение дублей (`merge.py`), —
зовёт `apply_status`: поля запроса и строка журнала пишутся одной транзакцией. Событие
`SalesInquiryStatusChanged` публикует вызывающий — у него свои поля события.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.models import InquiryStatus, SalesInquiry
from hospitality.modules.sales.steps import is_open
from hospitality.modules.sales.timeline_models import SalesStatusChange


def apply_status(
    session: AsyncSession,
    row: SalesInquiry,
    status: InquiryStatus,
    *,
    lost_reason: str | None,
    by_user_id: uuid.UUID | None,
    on_behalf_of_user_id: uuid.UUID | None,
    now: datetime,
) -> InquiryStatus:
    """Поставить статус и причину, отметить время подтверждения и закрытия, записать строку
    журнала. Вернуть прежний статус. Проверку перехода делает вызывающий."""
    previous = row.status
    row.status = status
    row.lost_reason = lost_reason
    if status is InquiryStatus.CONFIRMED:
        row.confirmed_at = now
    if not is_open(status):
        row.closed_at = now
    session.add(
        SalesStatusChange(
            inquiry_id=row.id,
            from_status=previous,
            to_status=status,
            lost_reason=lost_reason,
            by_user_id=by_user_id,
            on_behalf_of_user_id=on_behalf_of_user_id,
            changed_at=now,
        )
    )
    return previous
