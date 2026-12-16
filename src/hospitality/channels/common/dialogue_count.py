"""Диалоги гостей за окно времени — счётчик ведомости подписки (spec 0097 §2.1).

Диалог считается, если гость написал в нём хоть одно сообщение в окне: ответы бота и
кнопки персонала диалога не делают. Диалог Telegram живёт месяцами (один на чат), поэтому
счёт — по входящим сообщениям окна, а не по рождению диалога. Сообщения живут
`messages_retention_days` (spec 0032): окно старше этого срока даёт ложно малое число —
отсекает вызывающий (`modules/billing`).

Владелец таблицы сообщений — этот пакет, значит, и счёт здесь (P-5, канон
`events.count_escalations`). Вызывается внутри `tenant_context`; чужие диалоги отсекает
RLS (P-4). Окно полуоткрытое `[created_after, created_before)`.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import distinct, func, select

from hospitality.channels.common.models import Message, MessageDirection
from hospitality.shared.db import session_scope


async def count_guest_dialogues(*, created_after: datetime, created_before: datetime) -> int:
    """Сколько разных диалогов получили входящее сообщение гостя в окне."""
    async with session_scope() as session:
        total = await session.scalar(
            select(func.count(distinct(Message.conversation_id))).where(
                Message.direction == MessageDirection.INBOUND,
                Message.created_at >= created_after,
                Message.created_at < created_before,
            )
        )
    return int(total or 0)
