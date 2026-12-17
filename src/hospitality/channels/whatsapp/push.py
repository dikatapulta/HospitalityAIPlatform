"""Уведомление гостю в WhatsApp, когда он молчит: окно 24 часа и шаблоны (spec 0102 §4.2–4.3).

Доставка для реестра `channels/common/guest_push.py`, её зовут подписчики итога заявки
и поправки о возврате. Правило:

1. окно открыто (`last_inbound_at` + 24 часа − 10 минут запаса на расхождение часов) —
   текстом, тем же, что ушёл бы в Telegram;
2. закрыто или Meta ответила `131047` — одобренным шаблоном из конфига отеля на языке
   гостя (нет — на первом языке шаблона), параметр `{{1}}` — суть заявки;
3. шаблона нет — не уходит (`NO_TEMPLATE`, ERR-WHATSAPP-004), подписчик предупредит службу.

Отказ Meta по существу (4xx: шаблон не одобрен, язык не тот, номер недоступен) — тоже не
уходит (`CHANNEL_UNAVAILABLE`, ERR-WHATSAPP-004 с кодом Meta): повтор не поможет, а служба
должна узнать сразу. Сеть, 5xx и ограничения частоты пробрасываются — воркер повторит
событие (at-least-once, ADR-005).
В историю диалога подписчик пишет текст уведомления и при отправке шаблоном: гость видит
тот же смысл словами одобренного шаблона. Уведомление тратит дневной потолок исходящих
отеля (`ceiling.py`): сверх него — не уходит (`CHANNEL_UNAVAILABLE`), служба узнаёт об этом
тем же «⚠️»; вместо wamid наружу и в счётчик идёт `message_ref`.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Final

from hospitality.channels.common.guest_push import (
    GuestNotice,
    GuestPushOutcome,
    UndeliveredReason,
    register_guest_push,
)
from hospitality.channels.whatsapp.ceiling import within_daily_ceiling
from hospitality.channels.whatsapp.client import WhatsAppApiError, WhatsAppSender
from hospitality.channels.whatsapp.normalize import CHANNEL, message_ref
from hospitality.channels.whatsapp.store import Contact, load_contact, record_sent
from hospitality.platform.config import WhatsAppTemplate, load_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

ERR_WHATSAPP_PUSH_UNDELIVERED: Final = "ERR-WHATSAPP-004"
ERR_WHATSAPP_NOT_CONFIGURED: Final = "ERR-WHATSAPP-002"

WINDOW: Final = timedelta(hours=24)
WINDOW_MARGIN: Final = timedelta(minutes=10)

# Параметр шаблона Meta: без переводов строк, табуляций и длинных пробелов.
_SUMMARY_LIMIT: Final = 200
_WHITESPACE = re.compile(r"\s+")


def window_open(last_inbound_at: datetime, now: datetime | None = None) -> bool:
    return (now or utc_now()) < last_inbound_at + WINDOW - WINDOW_MARGIN


def template_language(template: WhatsAppTemplate, *preferred: str | None) -> str:
    """Язык шаблона: первый из `preferred`, на котором он одобрен (`en` ≈ `en_US`)."""
    for language in preferred:
        if not language:
            continue
        for code in template.languages:
            if code == language or code.split("_")[0] == language:
                return code
    return template.languages[0]


def summary_parameter(summary: str) -> str:
    flat = _WHITESPACE.sub(" ", summary).strip() or "—"
    return flat if len(flat) <= _SUMMARY_LIMIT else flat[: _SUMMARY_LIMIT - 1] + "…"


async def push_notice(
    conversation_id: uuid.UUID, chat_id: str, notice: GuestNotice, *, sender: WhatsAppSender
) -> GuestPushOutcome:
    """Доставить уведомление в диалог WhatsApp (внутри `tenant_context` события)."""
    settings = get_settings()
    missing = [
        name
        for name, value in (
            ("ENABLE_WHATSAPP", settings.enable_whatsapp),
            ("WHATSAPP_ACCESS_TOKEN", settings.whatsapp_access_token),
            ("WHATSAPP_PHONE_NUMBER_ID", settings.whatsapp_phone_number_id),
        )
        if not value
    ]
    if missing:
        logger.error(
            "whatsapp_not_configured", error_code=ERR_WHATSAPP_NOT_CONFIGURED, missing=missing
        )
        return _undelivered(notice, chat_id, UndeliveredReason.CHANNEL_UNAVAILABLE)
    contact = await load_contact(conversation_id)
    if contact is None or not await within_daily_ceiling(chat_id):
        return _undelivered(notice, chat_id, UndeliveredReason.CHANNEL_UNAVAILABLE)
    if window_open(contact.last_inbound_at):
        try:
            wamid = await sender.send_text(contact.wa_id, notice.text)
        except WhatsAppApiError as error:
            if not error.window_closed:
                return _rejected(error, notice, chat_id)
            logger.info("whatsapp_window_closed_by_meta", chat_id=chat_id)
        else:
            ref = message_ref(wamid) if wamid else None
            await record_sent(ref, "text")
            logger.info("whatsapp_push_sent", chat_id=chat_id, kind=notice.kind.value, mode="text")
            return GuestPushOutcome(delivered=True, external_message_id=ref)
    return await _push_template(contact, chat_id, notice, sender=sender)


async def _push_template(
    contact: Contact, chat_id: str, notice: GuestNotice, *, sender: WhatsAppSender
) -> GuestPushOutcome:
    async with session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    template = config.whatsapp_templates.get(notice.kind.value)
    if template is None:
        return _undelivered(notice, chat_id, UndeliveredReason.NO_TEMPLATE)
    language = template_language(template, notice.language, contact.language)
    try:
        wamid = await sender.send_template(
            contact.wa_id, template.name, language, [summary_parameter(notice.summary)]
        )
    except WhatsAppApiError as error:
        return _rejected(error, notice, chat_id)
    ref = message_ref(wamid) if wamid else None
    await record_sent(ref, "template", template_name=template.name)
    logger.info(
        "whatsapp_push_sent",
        chat_id=chat_id,
        kind=notice.kind.value,
        mode="template",
        template=template.name,
        language=language,
    )
    return GuestPushOutcome(delivered=True, external_message_id=ref)


def _rejected(error: WhatsAppApiError, notice: GuestNotice, chat_id: str) -> GuestPushOutcome:
    """Отказ Meta по существу — не доставлено; прочий сбой — исключением на повтор."""
    if not error.permanent:
        raise error
    return _undelivered(
        notice, chat_id, UndeliveredReason.CHANNEL_UNAVAILABLE, meta_code=error.meta_code
    )


def _undelivered(
    notice: GuestNotice,
    chat_id: str,
    reason: UndeliveredReason,
    *,
    meta_code: int | None = None,
) -> GuestPushOutcome:
    logger.warning(
        "whatsapp_push_undelivered",
        error_code=ERR_WHATSAPP_PUSH_UNDELIVERED,
        kind=notice.kind.value,
        reason=reason.value,
        meta_code=meta_code,
        chat_id=chat_id,
    )
    return GuestPushOutcome(delivered=False, reason=reason)


def register(*, sender: WhatsAppSender) -> None:
    """Положить доставку WhatsApp в реестр уведомлений (зовёт composition root воркера)."""

    async def push(
        conversation_id: uuid.UUID, chat_id: str, notice: GuestNotice
    ) -> GuestPushOutcome:
        return await push_notice(conversation_id, chat_id, notice, sender=sender)

    register_guest_push(CHANNEL, push)
