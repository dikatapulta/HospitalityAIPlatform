"""Ответ гостю в WhatsApp: отправка + история + счётчик (spec 0102 §4.1).

Копия канона `channels/telegram/outbound.py`: отправка не роняет вебхук, не ушедшее
встаёт в дожим (`redelivery.py`), в историю пишется только отправленное. Номер
(`to`) — из вебхука или `whatsapp_contacts`; в логи идёт псевдоним `chat_id`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

from hospitality.channels.common.store import record_outbound_message
from hospitality.channels.whatsapp.client import WhatsAppApiError, WhatsAppSender
from hospitality.channels.whatsapp.redelivery import queue_undelivered_reply
from hospitality.channels.whatsapp.store import record_sent
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


class ReplyDelivery(StrEnum):
    SENT = "sent"
    QUEUED = "queued"
    LOST = "lost"  # ERR-WHATSAPP-006 уже в логе


@dataclass(frozen=True)
class ReplyOutcome:
    delivery: ReplyDelivery
    external_message_id: str | None = None


async def send_reply(
    conversation_id: uuid.UUID,
    to: str,
    chat_id: str,
    text: str,
    *,
    sender: WhatsAppSender,
    correlation_id: str,
    idempotency_key: str | None = None,
    buttons: list[tuple[str, str]] | None = None,
) -> ReplyOutcome:
    """Отправить текст (опц. с кнопками) и записать его исходящим `Message`."""
    try:
        if buttons:
            wamid = await sender.send_buttons(to, text, buttons)
        else:
            wamid = await sender.send_text(to, text)
    except Exception as error:  # не роняем вебхук — но и не теряем ответ
        log_send_failure(error, chat_id=chat_id)
        queued = await queue_undelivered_reply(
            conversation_id, chat_id, text, idempotency_key=idempotency_key, buttons=buttons
        )
        return ReplyOutcome(ReplyDelivery.QUEUED if queued else ReplyDelivery.LOST)
    await record_outbound_message(
        conversation_id,
        text,
        correlation_id,
        external_message_id=wamid,
        idempotency_key=idempotency_key,
    )
    await record_sent(wamid, "buttons" if buttons else "text")
    return ReplyOutcome(ReplyDelivery.SENT, wamid)


def log_send_failure(error: Exception, *, chat_id: str) -> None:
    """WARNING `whatsapp_send_failed`: статус и код Meta, без номера и текста ошибки сети."""
    if isinstance(error, WhatsAppApiError):
        logger.warning(
            "whatsapp_send_failed",
            chat_id=chat_id,
            status_code=error.status_code,
            meta_code=error.meta_code,
            meta_title=error.title,
        )
    else:
        logger.warning("whatsapp_send_failed", chat_id=chat_id, error_type=type(error).__name__)
