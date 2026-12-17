"""Гостевая ветка WhatsApp — транспортная обвязка общего хода (spec 0102 §3.6, spec 0027 §2).

Сюда попадает только гость, уже давший согласие (гейт — в `service.py`). Нажатая
кнопка после согласия — старая кнопка экрана, ответа не требует. Непривязанный гость —
`common/binding.handle_unbound` без модели, ответ ЧП ему — один на окно чата
(`ceiling.emergency_reply_allowed`); привязанный — `run_guest_turn` с комнатой и Stay
привязки, лимит чата — по `stay_id`, как в вебе и Telegram. Ответ на фото, голос и прочее
не текстовое — под тем же лимитом чата: исходящее платное (spec 0102 §4.6).
"""

from __future__ import annotations

import uuid

from hospitality.ai.gateway.api import LlmProvider
from hospitality.channels.base import MessageKind, NormalizedMessage
from hospitality.channels.common.binding import handle_unbound
from hospitality.channels.common.chat_limits import refuse_if_rate_limited
from hospitality.channels.common.guest_turn import UNSUPPORTED_REPLY, run_guest_turn
from hospitality.channels.whatsapp.ceiling import emergency_reply_allowed
from hospitality.channels.whatsapp.client import WhatsAppSender
from hospitality.channels.whatsapp.outbound import send_reply
from hospitality.modules.guests import api as guests_api
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def handle_guest_message(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    inbound_message_id: uuid.UUID,
    *,
    wa_id: str,
    language: str | None,
    binding: guests_api.ActiveGuestSession | None,
    sender: WhatsAppSender,
    provider: LlmProvider | None,
    correlation_id: str,
) -> None:
    """Сообщение гостя после согласия (внутри `tenant_context` канала)."""

    async def reply(text: str, *, essential: bool = False) -> None:
        await send_reply(
            conversation_id,
            wa_id,
            normalized.chat_id,
            text,
            sender=sender,
            correlation_id=correlation_id,
            essential=essential,
        )

    async def emergency_reply(text: str) -> None:
        if await emergency_reply_allowed(normalized.chat_id):
            await reply(text, essential=True)

    if normalized.kind is MessageKind.CALLBACK:
        logger.info("guest_callback_ignored", chat_id=normalized.chat_id)
        return
    if normalized.kind is MessageKind.UNSUPPORTED or normalized.text is None:
        limit_key = str(binding.stay_id) if binding is not None else normalized.chat_id
        if not await refuse_if_rate_limited(limit_key, external_id=normalized.chat_id, reply=reply):
            await reply(UNSUPPORTED_REPLY)
        return
    if binding is None:
        await handle_unbound(
            conversation_id,
            normalized,
            kind=guests_api.GuestIdentityKind.WHATSAPP,
            language=language,
            reply=reply,
            emergency_reply=emergency_reply,
        )
        return
    await run_guest_turn(
        conversation_id,
        normalized.text,
        inbound_message_id,
        external_id=normalized.chat_id,
        rate_limit_key=str(binding.stay_id),
        reply=reply,
        provider=provider,
        verified_room_number=binding.room_number,
        verified_stay_id=binding.stay_id,
    )
