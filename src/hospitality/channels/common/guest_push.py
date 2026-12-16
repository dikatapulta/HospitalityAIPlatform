"""Уведомление гостю в канал его диалога, когда гость молчит (spec 0097 §4.2).

Итог заявки и поправку о возврате в работу собирают подписчики
`channels/telegram/notifications.py` и `reopen_notice.py` — для гостя любого канала.
Telegram они шлют сами, веб-чат забирает строку `messages` poll'ом, а канал, которому
для отправки нужно своё (WhatsApp: окно 24 часа, шаблоны, номер телефона), регистрирует
здесь доставку — composition root воркера, как подписчика (P-6). Ядро каналов транспорты
не импортирует (контракт import-linter 6): транспорт кладёт себя в реестр сам.

Доставка отвечает, ушло ли сообщение: «не ушло» — не сбой (его канал пробрасывает,
и воркер повторит событие), а штатный исход, о котором подписчик говорит службе.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass


class GuestNoticeKind(enum.StrEnum):
    """Вид уведомления — ключ шаблона канала (`TenantConfig.whatsapp_templates`)."""

    REQUEST_DONE = "request_done"
    REQUEST_DONE_PARTIAL = "request_done_partial"
    REQUEST_CANCELLED = "request_cancelled"
    REQUEST_REOPENED = "request_reopened"


@dataclass(frozen=True)
class GuestNotice:
    """Что сказать гостю: готовый текст на его языке и данные для шаблона канала."""

    kind: GuestNoticeKind
    # Текст, который ушёл бы гостю в открытом окне, — на его языке.
    text: str
    # Суть заявки — параметр `{{1}}` шаблона, если окно закрыто.
    summary: str
    # Язык гостя (`ru`, `kk`, `en`) — язык шаблона.
    language: str


class UndeliveredReason(enum.StrEnum):
    """Почему не ушло — от причины зависит, что сказать службе."""

    # Гость молчит дольше окна канала, а шаблона этого вида у отеля нет.
    NO_TEMPLATE = "no_template"
    # Канал не может отправить вовсе: не настроен, нет адреса гостя.
    CHANNEL_UNAVAILABLE = "channel_unavailable"


@dataclass(frozen=True)
class GuestPushOutcome:
    """Исход доставки: ушло (с id сообщения у провайдера) или не ушло — и почему."""

    delivered: bool
    external_message_id: str | None = None
    reason: UndeliveredReason | None = None


GuestPush = Callable[[uuid.UUID, str, GuestNotice], Awaitable[GuestPushOutcome]]

_PUSHES: dict[str, GuestPush] = {}


def register_guest_push(channel: str, push: GuestPush) -> None:
    """Доставка уведомлений в диалоги канала `channel` (зовёт `hospitality/worker.py`)."""
    _PUSHES[channel] = push


def unregister_guest_push(channel: str) -> None:
    """Снять доставку канала — для тестов, которые регистрируют свою."""
    _PUSHES.pop(channel, None)


async def push_to_guest(
    channel: str, conversation_id: uuid.UUID, chat_id: str, notice: GuestNotice
) -> GuestPushOutcome | None:
    """Доставить уведомление в диалог; None — у канала своей доставки нет (веб-чат).

    Вызывается внутри `tenant_context` события (его ставит доставщик outbox).
    """
    push = _PUSHES.get(channel)
    if push is None:
        return None
    return await push(conversation_id, chat_id, notice)
