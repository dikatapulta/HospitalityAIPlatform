"""Приём вебхука Telegram: диспетчер входящих (Task 0016/0017, P-4, P-7, P-8).

Оркестрация приёма без бизнес-логики: нормализация → маппинг чата на тенанта →
развилка «гость / персонал» → consent-gate гостя → идемпотентная запись. Что
делать с сохранённым сообщением, решают тонкие обработчики:

- гостевой чат → `guest.handle_guest_message`: привязанный кодом заселения гость
  (spec 0074) получает ход оркестратора (Task 0015, 0017), непривязанный — auth-only;
- staff-чат → `staff.handle_staff_message` трактует текст как команду закрытия
  заявки, а не как реплику гостю (ADR-011).

Развилка «кто персонал» — единственное место в системе, где это решается: чат
обязан входить в МНОЖЕСТВО staff-чатов тенанта (дефолтный
`TELEGRAM_STAFF_CHAT_ID` + чаты служб и чат утренней сводки из конфига тенанта;
состав множества и почему он такой — spec 0026 §4). Множество строк со
строгим равенством, а не сравнение с одной строкой: подстрочные совпадения
id тут недопустимы. Конфиг не прочитался — деградация В СТОРОНУ ГОСТЯ (только
дефолтный чат): сотрудник, которому ответил консьерж, — заметное неудобство,
гость с правами персонала — привилегия.

Consent-gate (spec 0029, issue #127) стоит МЕЖДУ развилкой и записью: гость без
актуального согласия не доходит ни до `insert_inbound_message` (содержимое его
сообщений не хранится), ни до оркестратора. Персонала гейт не касается — его
команды не гостевые данные.

Идемпотентность (P-8) — общая для обеих веток: и команда персонала, и реплика
гостя проходят `insert_inbound_message`, поэтому повтор апдейта (тот же update_id)
не создаёт второй записи и второго эффекта. У гейта своя опора — ключи
исходящих (`channels/telegram/consent.py`), потому что входящей строки там нет.

Маппинг чата на тенанта (Phase 0): один бот обслуживает демо-тенанта по slug из
окружения (`TELEGRAM_TENANT_SLUG`). Пер-чатовый маппинг (несколько отелей за одним
ботом) — Phase 1.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.ai.gateway.api import LlmProvider
from hospitality.channels.base import NormalizedMessage
from hospitality.channels.common.binding import resolve_binding, storable
from hospitality.channels.common.consent import is_consent_current
from hospitality.channels.common.store import (
    ensure_conversation,
    insert_inbound_message,
    load_consent_version,
)
from hospitality.channels.telegram.client import TelegramSender
from hospitality.channels.telegram.consent import handle_pre_consent
from hospitality.channels.telegram.guest import handle_guest_message
from hospitality.channels.telegram.normalize import CHANNEL, normalize_update
from hospitality.channels.telegram.outbound import send_reply
from hospitality.channels.telegram.schemas import TelegramUpdate
from hospitality.channels.telegram.staff import handle_staff_message
from hospitality.modules.guests import api as guests_api
from hospitality.platform.config import load_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

# Команда персонала упала неожиданной ошибкой (issue #43): сотрудник получил
# `STAFF_COMMAND_FAILED_REPLY`, вебхук — 200. Лог-код уровня ERROR (Sentry).
ERR_TELEGRAM_STAFF_COMMAND_FAILED = "ERR-TELEGRAM-008"

STAFF_COMMAND_FAILED_REPLY = (
    "⚠️ Сбой — команда могла не выполниться. Проверьте статус заявки "
    "и, если он не изменился, повторите."
)


async def process_update(
    update: TelegramUpdate,
    *,
    sender: TelegramSender,
    provider: LlmProvider | None,
    correlation_id: str,
) -> None:
    """Обработать одно обновление вебхука (после проверки секрета в router).

    `provider` переопределяют тесты (scripted-фейк); прод передаёт None → боевой
    провайдер модели `LLM_MODEL` (тот же приём подмены, что у `sender`).
    """
    normalized = normalize_update(update)
    if normalized is None:
        # Обновление, которое канал не ведёт: edited_message, channel_post, а также
        # вырожденный callback_query без data / со слишком старым сообщением. Нажатие
        # кнопки с data — полноценный вход (CALLBACK), сюда не попадает (spec 0021 П-2).
        logger.info("telegram_update_ignored", update_id=update.update_id)
        return

    tenant_id = await _resolve_tenant()
    if tenant_id is None:
        # Маппинг чата на тенанта не разрешился — ошибка окружения (сид/slug),
        # не гостя. Ответ 200 (не зацикливать ретраи Telegram), диагноз — в логах.
        return

    with tenant_context(tenant_id):
        conversation_id = await ensure_conversation(CHANNEL, normalized.chat_id)
        is_staff = normalized.chat_id in await _staff_chat_ids()

        if not is_staff and not is_consent_current(await load_consent_version(conversation_id)):
            # Consent-gate (spec 0029): до согласия гостя не сохраняется даже
            # содержимое сообщения — не то что вызывается LLM. Развилка «кто
            # персонал» стоит выше записи именно поэтому: команды сотрудника
            # согласия гостя не требуют и пишутся как раньше.
            await handle_pre_consent(
                conversation_id, normalized, sender=sender, correlation_id=correlation_id
            )
            return

        # Привязка гостя к Stay (spec 0074 §2) — до записи: попытка кода у
        # непривязанного ложится в `messages` без самого кода (§2.1).
        binding = (
            None
            if is_staff
            else await resolve_binding(guests_api.GuestIdentityKind.TELEGRAM, normalized.chat_id)
        )
        stored = normalized if is_staff or binding is not None else storable(normalized)
        message_id = await insert_inbound_message(conversation_id, stored, correlation_id)
        if message_id is None:
            # Повторная доставка того же update_id — второй Message не создаём (P-8).
            logger.info("telegram_duplicate_update", update_id=update.update_id)
            return

        logger.info(
            "telegram_message_stored",
            conversation_id=str(conversation_id),
            message_id=str(message_id),
            kind=normalized.kind.value,
            actor="staff" if is_staff else "guest",
        )
        if is_staff:
            await _handle_staff_message_safely(
                conversation_id, normalized, sender=sender, correlation_id=correlation_id
            )
        else:
            await handle_guest_message(
                conversation_id,
                normalized,
                message_id,
                binding=binding,
                sender=sender,
                provider=provider,
                correlation_id=correlation_id,
            )


async def _handle_staff_message_safely(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    sender: TelegramSender,
    correlation_id: str,
) -> None:
    """Команда персонала, которая не оставляет сотрудника в тишине (issue #43, аудит Б-5).

    Входящее уже закоммичено, и повтор апдейта гасит дедуп: 500 в ответ на
    упавшую команду ничего не чинит, а сотрудник, нажавший «Готово» при
    мигнувшей БД, не узнал бы, что заявка не закрыта. Команда могла и
    исполниться (упал шаг после перехода), поэтому текст не утверждает ни того,
    ни другого — он отправляет проверить статус.
    """
    try:
        await handle_staff_message(
            conversation_id, normalized, sender=sender, correlation_id=correlation_id
        )
    except Exception as error:
        # Канон `shared/errors.unhandled_error`: трейсбек в журнал и Sentry.
        logger.exception(
            "staff_command_failed",
            error_code=ERR_TELEGRAM_STAFF_COMMAND_FAILED,
            error_type=type(error).__name__,
            conversation_id=str(conversation_id),
            chat_id=normalized.chat_id,
        )
        await send_reply(
            conversation_id,
            normalized.chat_id,
            STAFF_COMMAND_FAILED_REPLY,
            sender=sender,
            correlation_id=correlation_id,
        )


async def _staff_chat_ids() -> frozenset[str]:
    """Чаты персонала тенанта: дефолтный из окружения, чаты служб, чат сводки.

    Состав множества и почему чат утренней сводки в нём — spec 0026 §4.

    Зовётся внутри `tenant_context`. Плата — один SELECT в `tenants` на входящее
    обновление; кэш конфига тенанта — общая задача Phase 1, не этой развилки.
    """
    default = get_settings().telegram_staff_chat_id
    try:
        async with session_scope() as session:
            config = await load_tenant_config(session, current_tenant_id())
    except AppError as error:
        # Деградация в сторону гостя: персоналом остаётся только дефолтный чат.
        logger.warning("staff_chats_config_unavailable", error_code=error.code)
        return frozenset({default}) - {""}
    return config.staff_chat_ids(default=default)


async def _resolve_tenant() -> uuid.UUID | None:
    """Тенант канала по slug из окружения (маппинг чата, Phase 0)."""
    settings = get_settings()
    async with platform_session_scope() as session:
        tenant_id: uuid.UUID | None = await session.scalar(
            select(Tenant.id).where(Tenant.slug == settings.telegram_tenant_slug)
        )
    if tenant_id is None:
        logger.warning("telegram_tenant_missing", tenant_slug=settings.telegram_tenant_slug)
    return tenant_id
