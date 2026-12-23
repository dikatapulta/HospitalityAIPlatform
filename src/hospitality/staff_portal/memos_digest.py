"""Утреннее уведомление «Вас ждут N записок» (spec 0077 §14.3, #1381).

Механика — канон утренней сводки (spec 0035 §8): воркер зовёт `send_memo_digests` раз в
`worker_daily_summary_interval_seconds`, и у каждого отеля проверяется, наступило ли его
время `memo_digest_local_time` в рабочий день (пн–пт минус `holidays` — календарь срока
объяснительной) и не прошло ли с него `DIGEST_LATE_AFTER`. Одна рассылка на сутки отеля:
отметка дня пишется после отправки, повтора по телефонам нет — как у сводки. Зовёт её задача
пуша (`run_push_lane`), а не общий цикл: служба пуша, которая не отвечает по 10 с, не держит
доставку событий (spec 0050 §6).

Кому и сколько — модуль (`memos_api.waiting_digest`): то же число, что у «Ждут меня» в меню.
Только телефоны с включёнными уведомлениями — сотрудники с живым членством
(`staff_push_journal.load_recipients`). В тексте — число и возраст, без заголовков и текстов
записок: уведомление видно на заблокированном экране (§9). В логах — id отеля и числа.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from typing import Final

import structlog

from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_push, staff_push_journal
from hospitality.platform.config import load_tenant_config
from hospitality.platform.staff_push import PushMessage
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.web_push import PushOutcome, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal import memos_waiting
from hospitality.staff_portal.memos import base_path

logger = get_logger(module=__name__)

# Код каталога (docs/runbooks/errors.md): тот же, что у прохода рассылки пуша — сбой рассылки.
ERR_MEMO_DIGEST_FAILED: Final = "ERR-PUSH-005"

# К вечеру «вас ждут с утра» устарело, а утром придёт новое — не копить.
DIGEST_TTL_SECONDS: Final = 12 * 3600
DIGEST_TAG: Final = "memo-digest"
# Пропущенное утро не догоняется (#1700): воркер простоял утро или деплой был вечером — позже
# этого от `memo_digest_local_time` «Вас ждут» в этот день не уходит, иначе пришло бы в 21:00.
DIGEST_LATE_AFTER: Final = timedelta(hours=3)


async def send_memo_digests() -> int:
    """Один проход по отелям; вернуть, скольким сотрудникам ушло. Пуша на контуре нет — 0.

    Сбой у отеля не отменяет остальных и пишется WARNING: отметка дня не записана — следующий
    проход повторит. Всё, что вырвалось целиком, ловит задача воркера (ERR-PUSH-005)."""
    if web_push_or_none() is None:
        return 0
    sent = 0
    for tenant in await staff_push_journal.list_push_tenants():
        with structlog.contextvars.bound_contextvars(tenant_id=str(tenant.id)):
            try:
                sent += await _send_tenant(tenant.id, tenant.slug)
            except Exception:
                logger.warning(
                    "memo_digest_failed", error_code=ERR_MEMO_DIGEST_FAILED, exc_info=True
                )
    return sent


async def _send_tenant(tenant_id: uuid.UUID, tenant_slug: str) -> int:
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError:
        return 0  # отель без конфига — раздела записок у него нет
    if not config.memos_enabled:
        return 0
    now = utc_now()
    local = now.astimezone(config.tzinfo)
    if not memos_api.is_working_day(local.date(), config.holidays):
        return 0
    start = datetime.combine(local.date(), time.fromisoformat(config.memo_digest_local_time))
    if not timedelta(0) <= local.replace(tzinfo=None) - start < DIGEST_LATE_AFTER:
        return 0
    with tenant_context(tenant_id):
        if await memos_api.digest_sent(local.date()):
            return 0
        recipients, _ = await staff_push_journal.load_recipients()
        phones = {recipient.user_id: recipient.subscriptions for recipient in recipients}
        digests = await memos_api.waiting_digest(list(phones))
        delivered = 0
        for digest in digests:
            message = PushMessage(
                title=texts.PUSH_TITLE,
                body=memos_waiting.digest_text(digest.count, digest.oldest_since, now),
                url=f"{base_path(tenant_slug)}/waiting",
                tag=DIGEST_TAG,
            )
            for subscription in phones[digest.user_id]:
                delivery = await staff_push.deliver(
                    subscription, message, ttl_seconds=DIGEST_TTL_SECONDS
                )
                delivered += delivery.outcome is PushOutcome.DELIVERED
        await memos_api.mark_digest_sent(local.date())
    logger.info(
        "memo_digest_sent", recipients=len(digests), subscribed=len(recipients), delivered=delivered
    )
    return len(digests)
