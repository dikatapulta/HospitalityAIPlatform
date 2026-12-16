"""Доставка итога гостю по каналу его диалога (spec 0027 §2, spec 0102 §4.2).

Подписчики итога (`notifications.py`) и поправки о возврате (`reopen_notice.py`) собирают
текст гостю для любого канала; куда и как он уходит, решается здесь:

- диалог Telegram — push через `TelegramSender`, как было;
- веб-чат — только строка `messages`: гость заберёт её poll'ом;
- канал со своей доставкой (WhatsApp) — `channels/common/guest_push`: окно 24 часа и
  шаблоны — его забота. Не ушло — служба заявки получает «⚠️ …» в свой чат: сообщение
  гостю, которое ему не пришло, кто-то из людей должен передать иначе.

Ключ предупреждения — от ключа итога: повторная доставка события второго «⚠️» не шлёт.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from hospitality.channels.common.guest_push import (
    GuestNotice,
    UndeliveredReason,
    push_to_guest,
)
from hospitality.channels.common.store import (
    ensure_conversation,
    notification_already_sent,
    record_outbound_message,
)
from hospitality.channels.telegram.client import TelegramSender
from hospitality.channels.telegram.normalize import CHANNEL
from hospitality.channels.telegram.routing import (
    ERR_TELEGRAM_STAFF_CHAT_NOT_CONFIGURED,
    current_correlation_id,
    log_routing,
    resolve_category,
    staff_chat_for_category,
)
from hospitality.modules.requests import api as requests_api
from hospitality.shared.config import get_settings
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Тексты службе по причине (founder-review 2026-12-16-pr1192-whatsapp): не уходит только
# в WhatsApp — у Telegram и веба окна нет.
_UNREACHABLE_HEAD: Final = "⚠️ {channel}: гостю {room} не ушло сообщение о заявке{number} — "
_UNREACHABLE_TAIL: Final = " Текст: «{text}». Сообщите гостю иначе — например, позвоните в номер."
GUEST_UNREACHABLE_TEXTS: Final = {
    UndeliveredReason.NO_TEMPLATE: _UNREACHABLE_HEAD
    + "он не писал больше суток, а шаблона для такого сообщения у отеля нет."
    + _UNREACHABLE_TAIL,
    UndeliveredReason.CHANNEL_UNAVAILABLE: _UNREACHABLE_HEAD
    + "канал сейчас не может его отправить."
    + _UNREACHABLE_TAIL,
}
_CHANNEL_LABELS: Final = {"whatsapp": "WhatsApp"}


@dataclass(frozen=True)
class GuestDelivery:
    """Исход: `delivered=False` — гостю не ушло, служба предупреждена, в историю не писать."""

    delivered: bool
    external_message_id: str | None = None


async def deliver_to_guest(
    conversation_id: uuid.UUID,
    channel: str,
    chat_id: str,
    notice: GuestNotice,
    *,
    request: requests_api.ServiceRequestRead,
    idempotency_key: str,
    sender: TelegramSender,
    default_staff_chat_id: str | None = None,
) -> GuestDelivery:
    """Отправить уведомление гостю в его канал; сбой отправки пробрасывается (ретрай воркера)."""
    if channel == CHANNEL:
        return GuestDelivery(True, await sender.send_message(chat_id, notice.text))
    outcome = await push_to_guest(channel, conversation_id, chat_id, notice)
    if outcome is None:
        return GuestDelivery(True)  # веб-чат: гость заберёт строку poll'ом
    if outcome.delivered:
        return GuestDelivery(True, outcome.external_message_id)
    await _warn_staff(
        request,
        notice,
        channel,
        outcome.reason or UndeliveredReason.CHANNEL_UNAVAILABLE,
        key=f"staff:guest_unreachable:{idempotency_key}",
        sender=sender,
        default_staff_chat_id=(
            get_settings().telegram_staff_chat_id
            if default_staff_chat_id is None
            else default_staff_chat_id
        ),
    )
    return GuestDelivery(False)


async def _warn_staff(
    request: requests_api.ServiceRequestRead,
    notice: GuestNotice,
    channel: str,
    reason: UndeliveredReason,
    *,
    key: str,
    sender: TelegramSender,
    default_staff_chat_id: str,
) -> None:
    """«⚠️ гостю не ушло» — в чат службы заявки (spec 0026), один раз на итог."""
    if await notification_already_sent(key):
        return
    category = await resolve_category(request.category_id)
    staff_chat_id = await staff_chat_for_category(category, default_staff_chat_id)
    if not staff_chat_id:
        # Отель без чатов служб в Telegram: о неушедшем скажет только журнал канала
        # (ERR-WHATSAPP-004) — spec 0102 §4.2, сигнал в кабинете — следующий шаг.
        logger.warning(
            "telegram_staff_chat_not_configured",
            error_code=ERR_TELEGRAM_STAFF_CHAT_NOT_CONFIGURED,
            notice_kind=notice.kind.value,
            request_id=str(request.id),
        )
        return
    log_routing(staff_chat_id, category, default_staff_chat_id)
    text = GUEST_UNREACHABLE_TEXTS[reason].format(
        channel=_CHANNEL_LABELS.get(channel, channel),
        room=f"комн. {request.room_number}" if request.room_number else "(комната не указана)",
        number=f" #{request.daily_number}" if request.daily_number is not None else "",
        text=notice.text,
    )
    sent_id = await sender.send_message(staff_chat_id, text)
    staff_conversation_id = await ensure_conversation(CHANNEL, staff_chat_id)
    await record_outbound_message(
        staff_conversation_id,
        text,
        current_correlation_id(),
        external_message_id=sent_id,
        idempotency_key=key,
        request_id=request.id,
    )
    logger.info(
        "staff_warned_guest_unreachable",
        request_id=str(request.id),
        channel=channel,
        kind=notice.kind.value,
        reason=reason.value,
    )
