"""Нормализация входящего WhatsApp → `NormalizedMessage` и ключ чата (spec 0102 §3).

Чистые функции. **Номер телефона гостя (`wa_id`) наружу не выходит:** адрес диалога —
псевдоним `wa-<32 hex>` (HMAC ключом `WHATSAPP_CHAT_KEY`), им же подписаны логи и
ключи лимитов. Сам номер нужен только отправке — его несёт вызывающая сторона.
Идентификатор сообщения Meta (wamid) несёт номер собеседника внутри себя, поэтому
дальше этого модуля и мест, где Meta его возвращает, идёт только `message_ref` — хэш.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Final

from hospitality.channels.base import MessageKind, NormalizedMessage, ReplyTo
from hospitality.channels.whatsapp.schemas import WhatsAppInboundMessage
from hospitality.shared.db import utc_now

CHANNEL: Final = "whatsapp"

CHAT_KEY_PREFIX: Final = "wa-"
_CHAT_KEY_HEX_LENGTH: Final = 32

# Ключи идемпотентности и исходящих живут в общей колонке `messages` (128 знаков).
_KEY_LIMIT: Final = 128

# Входящие, на которые канал не отвечает: реакция на сообщение, системное
# уведомление (смена номера), «гость открыл чат» без текста.
_IGNORED_TYPES: Final = frozenset({"reaction", "system", "request_welcome"})


def chat_key(wa_id: str, secret: str) -> str:
    """Псевдоним чата: `wa-` + 32 hex HMAC-SHA256 номера (§3.3). Стабилен, пока ключ тот же."""
    digits = wa_id.strip().lstrip("+")
    digest = hmac.new(secret.encode(), digits.encode(), hashlib.sha256).hexdigest()
    return CHAT_KEY_PREFIX + digest[:_CHAT_KEY_HEX_LENGTH]


def message_ref(wamid: str) -> str:
    """Идентификатор сообщения Meta для хранения: SHA-256 wamid, 64 hex (spec 0102 §3.4).

    wamid — base64 структуры, первым полем которой идёт номер собеседника (пример
    документации Meta): хранить его — хранить номер, и до согласия, и мимо ретеншна.
    Хэш стабилен — статус Meta и повтор вебхука находят строку по тому же значению.
    """
    return hashlib.sha256(wamid.encode()).hexdigest()


def bounded_key(prefix: str, value: str) -> str:
    """Ключ `prefix + value` в пределах колонки; длинный `value` — его SHA-256."""
    key = prefix + value
    if len(key) <= _KEY_LIMIT:
        return key
    return prefix + "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def message_time(message: WhatsAppInboundMessage) -> datetime:
    """Время сообщения по часам Meta (UTC); нечитаемое — время приёма."""
    try:
        return datetime.fromtimestamp(int(message.timestamp), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return utc_now()


def normalize_message(message: WhatsAppInboundMessage, chat_id: str) -> NormalizedMessage | None:
    """Входящее → нормализованное; None — канал на такое не отвечает (§3.4).

    `chat_id` — псевдоним (`chat_key`), не номер; wamid входящего и того, на что гость
    ответил, — `message_ref`. Нажатая кнопка — `CALLBACK` с id кнопки в `text`; фото,
    голос, документ, место и прочее — `UNSUPPORTED`.
    """
    if message.type in _IGNORED_TYPES:
        return None
    kind = MessageKind.UNSUPPORTED
    text: str | None = None
    if message.type == "text" and message.text is not None:
        kind, text = MessageKind.TEXT, message.text.body
    elif (
        message.type == "interactive"
        and message.interactive is not None
        and message.interactive.button_reply is not None
    ):
        kind, text = MessageKind.CALLBACK, message.interactive.button_reply.id
    reply_to = (
        ReplyTo(external_message_id=message_ref(message.context.id))
        if message.context is not None and message.context.id
        else None
    )
    ref = message_ref(message.id)
    return NormalizedMessage(
        channel=CHANNEL,
        chat_id=chat_id,
        external_message_id=ref,
        idempotency_key=bounded_key("whatsapp:message:", ref),
        kind=kind,
        text=text,
        reply_to=reply_to,
        actor_external_id=chat_id,
    )
