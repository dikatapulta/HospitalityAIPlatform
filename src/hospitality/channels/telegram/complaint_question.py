"""Вопрос гостю после итога жалобы — подписчик `complaint.resolved` (spec 0119 §5, #1939).

Веб-чат забирает строку `messages` poll'ом и рисует кнопки сам (`channels/web/feedback`),
в Telegram уходит сообщение с inline-кнопками. Тексты, кнопки и запись ответа — общие,
`channels/common/complaint_question.py`; здесь — доставка, как у `notifications.py` рядом: сбой
отправки пробрасывается, воркер повторит событие (ADR-005), второго вопроса не даёт ключ.

Не спрашиваем: дело успели открыть снова или ответ уже есть (решает домен), гость выехал,
диалога нет, канал без своих кнопок (WhatsApp) — тогда ответ вносит ответственный.
"""

from __future__ import annotations

import uuid
from typing import Any

from hospitality.channels.base import NormalizedMessage
from hospitality.channels.common import complaint_question
from hospitality.channels.common.consent import normalize_language
from hospitality.channels.common.store import (
    load_conversation_address,
    load_request_origin_conversation,
    notification_already_sent,
    record_outbound_message,
)
from hospitality.channels.telegram.client import TelegramSender
from hospitality.channels.telegram.normalize import CHANNEL
from hospitality.channels.telegram.outbound import send_reply
from hospitality.channels.telegram.routing import current_correlation_id
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.guests import api as guests_api
from hospitality.shared.events import subscribe
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Имя канала — значение `conversations.channel` (`channels/web/service.CHANNEL`): транспорты друг
# друга не импортируют.
_WEB_CHANNEL = "web"


def register(*, sender: TelegramSender) -> None:
    """Подписать вопрос на `complaint.resolved` — зовёт `hospitality/worker.py`."""

    async def on_complaint_resolved(event: feedback_api.ComplaintResolved) -> None:
        await ask_guest_after_outcome(event, sender=sender)

    subscribe(feedback_api.ComplaintResolved, on_complaint_resolved)


async def ask_guest_after_outcome(
    event: feedback_api.ComplaintResolved, *, sender: TelegramSender
) -> None:
    """Задать вопрос в диалоге жалобы — один раз на каждый итог."""
    question = await feedback_api.question_after_outcome(event.complaint_id)
    if question is None:
        _log_skipped(event.complaint_id, "nothing_to_ask")
        return
    if await guests_api.get_active_stay(question.stay_id) is None:
        _log_skipped(event.complaint_id, "guest_left")
        return
    conversation_id = question.conversation_id
    if conversation_id is None and question.rated_request_id is not None:
        # Палец вниз: диалог — тот, где гость просил оценённую заявку.
        conversation_id = await load_request_origin_conversation(question.rated_request_id)
    address = (
        await load_conversation_address(conversation_id) if conversation_id is not None else None
    )
    if conversation_id is None or address is None:
        _log_skipped(event.complaint_id, "no_conversation")
        return
    channel, chat_id = address
    if channel not in (CHANNEL, _WEB_CHANNEL):
        _log_skipped(event.complaint_id, "channel_without_buttons")
        return
    key = complaint_question.question_key(question.card_request_id)
    if await notification_already_sent(key):
        _log_skipped(event.complaint_id, "duplicate")
        return
    text = complaint_question.question_text(question.number, question.language)
    sent_id = None
    if channel == CHANNEL:
        sent_id = await sender.send_message(
            chat_id, text, reply_markup=_keyboard(question.complaint_id, question.language)
        )
    await record_outbound_message(
        conversation_id,
        text,
        current_correlation_id(),
        external_message_id=sent_id,
        idempotency_key=key,
        # По карточке дела веб-чат находит вопрос и ставит под ним кнопки.
        request_id=question.card_request_id,
    )
    logger.info("complaint_question_asked", complaint_id=str(event.complaint_id), channel=channel)


async def handle_answer_button(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    stay_id: uuid.UUID | None,
    sender: TelegramSender,
    correlation_id: str,
) -> bool:
    """Гость нажал кнопку вопроса: записать, ответить, убрать кнопки; False — кнопка не наша."""
    text = await complaint_question.answer_from_button(
        normalized.text, stay_id=stay_id, language=normalize_language(normalized.actor_language)
    )
    if text is None:
        return False
    await _settle_button(normalized, sender=sender)
    await send_reply(
        conversation_id, normalized.chat_id, text, sender=sender, correlation_id=correlation_id
    )
    return True


def _keyboard(complaint_id: uuid.UUID, language: str | None) -> dict[str, Any]:
    """По одной в ряд: надписи — фразы, две рядом телефон обрезал бы."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data}]
            for data, label in complaint_question.answer_buttons(complaint_id, language)
        ]
    }


async def _settle_button(normalized: NormalizedMessage, *, sender: TelegramSender) -> None:
    """Погасить «часики» и убрать кнопки — best-effort, как прочие удобства Bot API."""
    try:
        if normalized.callback_id is not None:
            await sender.answer_callback_query(normalized.callback_id, "")
        if normalized.reply_to is not None:
            await sender.edit_message_reply_markup(
                normalized.chat_id, normalized.reply_to.external_message_id, None
            )
    except Exception as error:
        logger.warning("telegram_keyboard_edit_failed", error=str(error))


def _log_skipped(complaint_id: uuid.UUID, reason: str) -> None:
    logger.info("complaint_question_skipped", complaint_id=str(complaint_id), reason=reason)
