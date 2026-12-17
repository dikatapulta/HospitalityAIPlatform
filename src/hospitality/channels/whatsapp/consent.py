"""Consent-gate канала WhatsApp (spec 0102 §3.5, spec 0029 §4).

Как у Telegram (`channels/telegram/consent.py` — доводы там): до нажатия кнопки
согласия текущей версии канал не зовёт модель, не хранит текст гостя и не хранит его
номер. Тексты и версия — общие (`channels/common/consent.py`). Своё у WhatsApp:

- **три кнопки** «Жалғастыру» · «Продолжить» · «Continue» под текстом на трёх языках:
  языка клиента вебхук не сообщает, и нажатая кнопка выбирает язык приветствия и
  дальнейших подсказок (`whatsapp_contacts.language`);
- **экран — на каждое сообщение до согласия**, под лимитом spec 0023 по ключу чата:
  команды `/start` в WhatsApp нет, и гость, пролиставший экран, иначе остался бы без
  кнопок. Повтор вебхука гасит ключ исходящего `guest:consent_prompt:<ref>` (`ref` —
  хэш wamid, `normalize.message_ref`);
- **ответ ЧП — один на окно чата** (`ceiling.emergency_reply_allowed`): перехват ЧП стоит
  раньше лимита чата, а исходящее платное.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from hospitality.channels.base import MessageKind, NormalizedMessage
from hospitality.channels.common.binding import (
    answer_emergency_without_alarm,
    bind_prompt,
    resolve_binding,
)
from hospitality.channels.common.chat_limits import refuse_if_rate_limited
from hospitality.channels.common.consent import (
    CONSENT_LANGUAGES,
    CONSENT_VERSION,
    consent_text,
    normalize_language,
    raw_button_label,
)
from hospitality.channels.common.greeting import greeting_text
from hospitality.channels.common.store import notification_already_sent, record_consent
from hospitality.channels.whatsapp.ceiling import emergency_reply_allowed
from hospitality.channels.whatsapp.client import WhatsAppSender
from hospitality.channels.whatsapp.normalize import bounded_key
from hospitality.channels.whatsapp.outbound import ReplyDelivery, send_reply
from hospitality.channels.whatsapp.store import remember_contact
from hospitality.modules.guests import api as guests_api
from hospitality.shared.config import get_settings
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_guest_consent

logger = get_logger(module=__name__)

# id кнопки: `consent:<версия>:<язык>` — устаревшая кнопка согласием на новый текст
# не считается (spec 0029 §6).
_PREFIX: Final = "consent"
_SEPARATOR: Final = ":"


def consent_button_id(language: str, version: str = CONSENT_VERSION) -> str:
    return _SEPARATOR.join((_PREFIX, version, language))


def parse_consent_button(data: str | None) -> tuple[str, str | None] | None:
    """(версия, язык) из id кнопки; None — это не кнопка согласия."""
    if not data:
        return None
    prefix, separator, rest = data.partition(_SEPARATOR)
    if prefix != _PREFIX or not separator or not rest:
        return None
    version, _, language = rest.partition(_SEPARATOR)
    return version, normalize_language(language)


def consent_buttons() -> list[tuple[str, str]]:
    """Три кнопки в порядке текстов экрана: kk, ru, en."""
    return [(consent_button_id(code), raw_button_label(code)) for code in CONSENT_LANGUAGES]


def consent_screen_text() -> str:
    """Текст на трёх языках; ссылка — на страницу политики отеля канала (spec 0029 §11)."""
    return consent_text(None, tenant_slug=get_settings().whatsapp_tenant_slug)


async def handle_pre_consent(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    wa_id: str,
    received_at: datetime,
    sender: WhatsAppSender,
    correlation_id: str,
) -> None:
    """Гость без согласия текущей версии (внутри `tenant_context`): экран, ЧП или согласие."""
    if normalized.kind is MessageKind.TEXT and await _answer_emergency(
        conversation_id, normalized, wa_id=wa_id, sender=sender, correlation_id=correlation_id
    ):
        return
    if normalized.kind is MessageKind.CALLBACK:
        parsed = parse_consent_button(normalized.text)
        if parsed is not None and parsed[0] == CONSENT_VERSION:
            await _grant(
                conversation_id,
                normalized,
                wa_id=wa_id,
                language=parsed[1],
                received_at=received_at,
                sender=sender,
                correlation_id=correlation_id,
            )
            return
    await _prompt(
        conversation_id, normalized, wa_id=wa_id, sender=sender, correlation_id=correlation_id
    )


async def _answer_emergency(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    wa_id: str,
    sender: WhatsAppSender,
    correlation_id: str,
) -> bool:
    """ЧП до согласия (spec 0029 §4): текст ЧП без записи и без тревоги; True — перехвачено.

    Повтор вебхука гасит ключ исходящего; новый ЧП-маркер того же чата внутри окна
    `ceiling.EMERGENCY_REPLY_INTERVAL_SECONDS` остаётся без второго ответа.
    """
    key = bounded_key("guest:emergency_before_consent:", normalized.idempotency_key)

    async def reply(text: str) -> None:
        if await notification_already_sent(key):
            return
        if not await emergency_reply_allowed(normalized.chat_id):
            return
        await send_reply(
            conversation_id,
            wa_id,
            normalized.chat_id,
            text,
            sender=sender,
            correlation_id=correlation_id,
            idempotency_key=key,
            essential=True,
        )

    return await answer_emergency_without_alarm(
        conversation_id,
        normalized.text or "",
        chat_id=normalized.chat_id,
        reply=reply,
        before_consent=True,
    )


async def _grant(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    wa_id: str,
    language: str | None,
    received_at: datetime,
    sender: WhatsAppSender,
    correlation_id: str,
) -> None:
    """Записать согласие и номер, поздороваться на выбранном языке — один раз на версию."""
    await record_consent(conversation_id, CONSENT_VERSION)
    await remember_contact(conversation_id, wa_id, received_at, language=language)
    logger.info(
        "guest_consent_granted",
        conversation_id=str(conversation_id),
        consent_version=CONSENT_VERSION,
        language=language or "all",
    )
    record_guest_consent("granted")
    key = f"guest:consent_granted:{conversation_id}:{CONSENT_VERSION}"
    if await notification_already_sent(key):
        return
    greeting = await greeting_text(language)
    if await resolve_binding(guests_api.GuestIdentityKind.WHATSAPP, normalized.chat_id) is None:
        greeting += "\n\n" + await bind_prompt(language)
    await send_reply(
        conversation_id,
        wa_id,
        normalized.chat_id,
        greeting,
        sender=sender,
        correlation_id=correlation_id,
        idempotency_key=key,
    )


async def _prompt(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    wa_id: str,
    sender: WhatsAppSender,
    correlation_id: str,
) -> None:
    """Экран согласия с тремя кнопками — под лимитом чата (spec 0023)."""

    async def reply(text: str) -> None:
        await send_reply(
            conversation_id,
            wa_id,
            normalized.chat_id,
            text,
            sender=sender,
            correlation_id=correlation_id,
        )

    if await refuse_if_rate_limited(
        normalized.chat_id, external_id=normalized.chat_id, reply=reply
    ):
        return
    key = bounded_key("guest:consent_prompt:", normalized.external_message_id)
    if await notification_already_sent(key):
        return  # повтор того же вебхука
    outcome = await send_reply(
        conversation_id,
        wa_id,
        normalized.chat_id,
        consent_screen_text(),
        sender=sender,
        correlation_id=correlation_id,
        idempotency_key=key,
        buttons=consent_buttons(),
    )
    if outcome.delivery in (ReplyDelivery.LOST, ReplyDelivery.CAPPED):
        return
    logger.info(
        "guest_consent_required",
        conversation_id=str(conversation_id),
        consent_version=CONSENT_VERSION,
        prompted=True,
    )
    record_guest_consent("prompted")
