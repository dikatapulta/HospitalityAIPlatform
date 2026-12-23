"""Дожим ответа в WhatsApp, не ушедшего с первой попытки (spec 0102 §4.1).

Копия канона `channels/telegram/redelivery.py` — доводы, срок годности и порядок двух
проверок («уже отправлено» раньше «слишком старо») там. Отличие одно: адрес. Номер
гостя в outbox не кладётся — событие несёт псевдоним чата и диалог, а номер дожим берёт
из `whatsapp_contacts` в момент отправки. Номера нет (гость не дал согласия, диалог
удалён) — ответ потерян: `ERR-WHATSAPP-006`, `reason=no_contact`. Канал выключен или без
токена (`ENABLE_WHATSAPP`, те же настройки, что проверяет `push.py`) — тоже потерян, `reason=disabled`:
выключатель останавливает и ответы, вставшие в дожим до него, как итог заявки (`push.py`).
Дневной потолок отеля (`ceiling.py`) дожим не тратит: ответ учтён первой попыткой.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import ClassVar, Final

import structlog

from hospitality.channels.common.store import notification_already_sent, record_outbound_message
from hospitality.channels.whatsapp.client import WhatsAppSender
from hospitality.channels.whatsapp.normalize import message_ref
from hospitality.channels.whatsapp.store import load_contact, record_sent
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import DomainEvent, publish, subscribe
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Ответ гостю в WhatsApp потерян окончательно (docs/runbooks/errors.md, R-8).
ERR_WHATSAPP_REPLY_LOST: Final = "ERR-WHATSAPP-006"

# Тот же срок годности, что у Telegram (spec 0016 §Идемпотентность): окно 24 часа
# с ним не спорит — ответ дожимается в первые 10 минут после сообщения гостя.
REPLY_MAX_AGE_SECONDS: Final = 600.0


class WhatsAppReplyUndelivered(DomainEvent):
    """Ответ гостю не ушёл с первой попытки — его дожимает воркер.

    `chat_id` — псевдоним чата (`wa-…`), не номер. `buttons` — кнопки ответа (id, надпись).
    """

    event_name: ClassVar[str] = "whatsapp_reply.undelivered"

    conversation_id: uuid.UUID
    chat_id: str
    text: str
    idempotency_key: str
    queued_at: datetime
    buttons: list[tuple[str, str]] | None = None


async def queue_undelivered_reply(
    conversation_id: uuid.UUID,
    chat_id: str,
    text: str,
    *,
    idempotency_key: str | None,
    buttons: list[tuple[str, str]] | None = None,
) -> bool:
    """Поставить ответ в outbox; True — встал, False — потерян (ERROR уже в логе)."""
    if await load_contact(conversation_id) is None:
        # До согласия номера нет — дожимать некуда; следующее сообщение гостя
        # покажет экран согласия заново (spec 0102 §3.5).
        _log_lost("no_contact", conversation_id, chat_id)
        return False
    event = WhatsAppReplyUndelivered(
        conversation_id=conversation_id,
        chat_id=chat_id,
        text=text,
        idempotency_key=idempotency_key or f"whatsapp:reply:{uuid.uuid4()}",
        queued_at=utc_now(),
        buttons=buttons,
    )
    try:
        async with session_scope() as session:
            await publish(session, event)
    except Exception:
        _log_lost("queue_failed", conversation_id, chat_id, exc_info=True)
        return False
    logger.warning("whatsapp_reply_queued", conversation_id=str(conversation_id), chat_id=chat_id)
    return True


async def redeliver_reply(event: WhatsAppReplyUndelivered, *, sender: WhatsAppSender) -> None:
    """Подписчик `whatsapp_reply.undelivered`: сбой отправки пробрасывается — это ретрай."""
    if await notification_already_sent(event.idempotency_key):
        logger.info("whatsapp_reply_redelivery_skipped", chat_id=event.chat_id)
        return
    age_seconds = (utc_now() - event.queued_at).total_seconds()
    if age_seconds > REPLY_MAX_AGE_SECONDS:
        _log_lost("too_stale", event.conversation_id, event.chat_id, age_seconds=round(age_seconds))
        return
    settings = get_settings()
    if not (
        settings.enable_whatsapp
        and settings.whatsapp_access_token
        and settings.whatsapp_phone_number_id
    ):
        _log_lost("disabled", event.conversation_id, event.chat_id)
        return
    contact = await load_contact(event.conversation_id)
    if contact is None:
        _log_lost("no_contact", event.conversation_id, event.chat_id)
        return
    if event.buttons:
        wamid = await sender.send_buttons(contact.wa_id, event.text, event.buttons)
    else:
        wamid = await sender.send_text(contact.wa_id, event.text)
    ref = message_ref(wamid) if wamid else None
    await record_outbound_message(
        event.conversation_id,
        event.text,
        _correlation_id(),
        external_message_id=ref,
        idempotency_key=event.idempotency_key,
    )
    await record_sent(ref, "buttons" if event.buttons else "text")
    logger.info(
        "whatsapp_reply_redelivered",
        conversation_id=str(event.conversation_id),
        chat_id=event.chat_id,
        age_seconds=round(age_seconds),
    )


def _correlation_id() -> str:
    """След подписчика — событие (его восстановил доставщик outbox), §10.2."""
    value = structlog.contextvars.get_contextvars().get("correlation_id")
    return value if isinstance(value, str) else ""


def _log_lost(
    reason: str,
    conversation_id: uuid.UUID,
    chat_id: str,
    *,
    exc_info: bool = False,
    age_seconds: int | None = None,
) -> None:
    logger.error(
        "whatsapp_reply_lost",
        error_code=ERR_WHATSAPP_REPLY_LOST,
        reason=reason,
        conversation_id=str(conversation_id),
        chat_id=chat_id,
        age_seconds=age_seconds,
        exc_info=exc_info,
    )


def register(*, sender: WhatsAppSender) -> None:
    """Подписать дожим на своё событие (зовёт composition root воркера)."""

    async def on_whatsapp_reply_undelivered(event: WhatsAppReplyUndelivered) -> None:
        await redeliver_reply(event, sender=sender)

    subscribe(WhatsAppReplyUndelivered, on_whatsapp_reply_undelivered)
