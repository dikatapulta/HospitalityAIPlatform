"""Диалоги гостей за окно — счётчик ведомости подписки (spec 0097 §2.1).

Диалог в окне — тот, где гость написал хоть раз: два сообщения одного диалога — один
диалог, ответ бота диалога не делает, окно полуоткрытое, чужой отель не виден.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from hospitality.channels.common.dialogue_count import count_guest_dialogues
from hospitality.channels.common.models import Message, MessageContentKind, MessageDirection
from hospitality.channels.common.store import ensure_conversation
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context


async def _message(tenant_id: uuid.UUID, chat: str, *, at: datetime, inbound: bool = True) -> None:
    with tenant_context(tenant_id):
        conversation_id = await ensure_conversation("web", chat)
        async with session_scope() as session:
            session.add(
                Message(
                    conversation_id=conversation_id,
                    direction=MessageDirection.INBOUND if inbound else MessageDirection.OUTBOUND,
                    content_kind=MessageContentKind.TEXT,
                    text="текст",
                    correlation_id="corr",
                    created_at=at,
                )
            )


async def test_counts_dialogues_with_a_guest_message_in_the_window(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, tenant_b = two_tenants
    start = utc_now().replace(microsecond=0) - timedelta(days=1)
    end = start + timedelta(hours=12)
    await _message(tenant_a, "chat-1", at=start)
    await _message(tenant_a, "chat-1", at=start + timedelta(hours=1))
    await _message(tenant_a, "chat-2", at=start + timedelta(hours=2))
    await _message(tenant_a, "chat-3", at=start + timedelta(hours=3), inbound=False)
    await _message(tenant_a, "chat-4", at=end)
    await _message(tenant_a, "chat-5", at=start - timedelta(seconds=1))
    await _message(tenant_b, "chat-1", at=start + timedelta(hours=1))

    with tenant_context(tenant_a):
        assert await count_guest_dialogues(created_after=start, created_before=end) == 2
