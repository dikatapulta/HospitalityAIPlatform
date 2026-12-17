"""Приём вебхука WhatsApp: диспетчер входящих и статусов (spec 0102 §3, §4.4–4.5).

Порядок — как у Telegram (`channels/telegram/service.py`): нормализация → тенант канала
→ consent-gate → привязка → идемпотентная запись → обработчик. Ветки персонала нет:
WhatsApp — только гостевой канал (§6). Чужой `phone_number_id` отбрасывается: за одним
приложением Meta могут висеть другие номера, а отель у инсталляции один.

Подпись тела проверена до разбора (`router.py`). Исключение обработки уходит наружу
(500): Meta повторит доставку, дубль погасит ключ входящего (P-8).
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select

from hospitality.ai.gateway.api import LlmProvider
from hospitality.channels.common.binding import resolve_binding, storable
from hospitality.channels.common.consent import is_consent_current
from hospitality.channels.common.store import (
    ensure_conversation,
    insert_inbound_message,
    load_consent_version,
)
from hospitality.channels.whatsapp.client import WhatsAppSender
from hospitality.channels.whatsapp.consent import handle_pre_consent
from hospitality.channels.whatsapp.guest import handle_guest_message
from hospitality.channels.whatsapp.normalize import (
    CHANNEL,
    chat_key,
    message_ref,
    message_time,
    normalize_message,
)
from hospitality.channels.whatsapp.schemas import (
    WhatsAppInboundMessage,
    WhatsAppStatus,
    WhatsAppWebhook,
)
from hospitality.channels.whatsapp.store import apply_status, remember_contact
from hospitality.modules.guests import api as guests_api
from hospitality.platform.models import Tenant
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_WHATSAPP_NOT_CONFIGURED: Final = "ERR-WHATSAPP-002"
ERR_WHATSAPP_MESSAGE_FAILED: Final = "ERR-WHATSAPP-005"


def missing_settings(settings: Settings) -> list[str]:
    """Пустые настройки, без которых канал не работает; секрет вебхука проверяет router."""
    required = {
        "WHATSAPP_CHAT_KEY": settings.whatsapp_chat_key,
        "WHATSAPP_ACCESS_TOKEN": settings.whatsapp_access_token,
        "WHATSAPP_PHONE_NUMBER_ID": settings.whatsapp_phone_number_id,
    }
    return [name for name, value in required.items() if not value]


async def process_webhook(
    payload: WhatsAppWebhook,
    *,
    sender: WhatsAppSender,
    provider: LlmProvider | None,
    correlation_id: str,
) -> None:
    """Обработать подписанный вебхук: входящие гостей и статусы отправленного."""
    settings = get_settings()
    missing = missing_settings(settings)
    tenant_id = await _resolve_tenant(settings) if not missing else None
    if tenant_id is None and not missing:
        missing = ["WHATSAPP_TENANT_SLUG"]
    if missing or tenant_id is None:
        logger.error(
            "whatsapp_not_configured", error_code=ERR_WHATSAPP_NOT_CONFIGURED, missing=missing
        )
        return
    with tenant_context(tenant_id):
        for entry in payload.entry:
            for change in entry.changes:
                if change.field != "messages":
                    continue
                metadata = change.value.metadata
                if (
                    metadata is None
                    or metadata.phone_number_id != settings.whatsapp_phone_number_id
                ):
                    logger.warning("whatsapp_webhook_rejected", reason="foreign_number")
                    continue
                for status in change.value.statuses:
                    await _apply_status(status)
                for message in change.value.messages:
                    await _process_message(
                        message,
                        settings=settings,
                        sender=sender,
                        provider=provider,
                        correlation_id=correlation_id,
                    )


async def _process_message(
    message: WhatsAppInboundMessage,
    *,
    settings: Settings,
    sender: WhatsAppSender,
    provider: LlmProvider | None,
    correlation_id: str,
) -> None:
    chat_id = chat_key(message.from_, settings.whatsapp_chat_key)
    normalized = normalize_message(message, chat_id)
    if normalized is None:
        logger.info("whatsapp_message_ignored", chat_id=chat_id, message_type=message.type)
        return
    received_at = message_time(message)
    wa_id = message.from_
    conversation_id = await ensure_conversation(CHANNEL, chat_id)
    if not is_consent_current(await load_consent_version(conversation_id)):
        # До согласия не хранится ни текст, ни номер (spec 0029 §4, spec 0102 §3.3).
        await handle_pre_consent(
            conversation_id,
            normalized,
            wa_id=wa_id,
            received_at=received_at,
            sender=sender,
            correlation_id=correlation_id,
        )
        return
    binding = await resolve_binding(guests_api.GuestIdentityKind.WHATSAPP, chat_id)
    stored = normalized if binding is not None else storable(normalized)
    message_id = await insert_inbound_message(conversation_id, stored, correlation_id)
    if message_id is None:
        logger.info("whatsapp_duplicate_message", chat_id=chat_id)
        return
    language = await remember_contact(conversation_id, wa_id, received_at)
    logger.info(
        "whatsapp_message_stored",
        conversation_id=str(conversation_id),
        message_id=str(message_id),
        kind=normalized.kind.value,
        bound=binding is not None,
    )
    await handle_guest_message(
        conversation_id,
        normalized,
        message_id,
        wa_id=wa_id,
        language=language,
        binding=binding,
        sender=sender,
        provider=provider,
        correlation_id=correlation_id,
    )


async def _apply_status(status: WhatsAppStatus) -> None:
    """Статус отправленного → счётчик (§4.4); `failed` — WARNING с кодом Meta (§4.5)."""
    pricing = status.pricing
    await apply_status(
        message_ref(status.id),
        status.status,
        billable=pricing.billable if pricing is not None else None,
        pricing_category=pricing.category if pricing is not None else None,
    )
    if status.status != "failed":
        return
    error = status.errors[0] if status.errors else None
    logger.warning(
        "whatsapp_message_failed",
        error_code=ERR_WHATSAPP_MESSAGE_FAILED,
        meta_code=error.code if error is not None else None,
        meta_title=error.title if error is not None else None,
    )


async def _resolve_tenant(settings: Settings) -> uuid.UUID | None:
    """Тенант канала по slug из окружения — один номер на инсталляцию, как бот Telegram."""
    async with platform_session_scope() as session:
        tenant_id: uuid.UUID | None = await session.scalar(
            select(Tenant.id).where(Tenant.slug == settings.whatsapp_tenant_slug)
        )
    return tenant_id
