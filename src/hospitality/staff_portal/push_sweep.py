"""Рассылка пуша на телефоны персонала (spec 0050 §6, issue #477).

Воркер зовёт `run_push_sweep` своей задачей рядом с циклом, раз в
`WORKER_STAFF_PUSH_INTERVAL_SECONDS`, по образцу медленной полосы (#511):
зависшая служба пуша не держит доставку событий. Воркер — второй composition
root, и этот модуль — единственное, что он берёт из кабинета (узкое исключение
контракта 7 import-linter).

Проход по отелю:
1. подписанные сотрудники с живым членством (`staff_push_journal.load_recipients`);
2. `signal.build_signal` — раз на группу «уровень + службы + этажи» (spec 0053
   §4): у группы ответ сигнала один, адресаты — те же, что у вкладки (P-12);
3. у каждого сотрудника — что нового против журнала, как `signal.js`
   `compare()`; новое уходит на все его телефоны. Тем же журналом — напоминание об «Уроке
   дня» раз в день (`lesson_push.py`, spec 0114 §8);
4. журнал записывается целиком: в нём остаётся только то, что зовёт сейчас;
5. наступившие сроки задач «Продаж» (`sales_push.py`, spec 0098 §8), пороги бюджетов и закупки
   сверх лимита (`budgets_push.py`, spec 0093 §5) — тем же сотрудникам.

Первое включение (ни один телефон сотрудника его не прошёл) — тихо, кроме
срочных (spec 0039 §3.3). Ключ пишется, если дошло хотя бы на один телефон или
телефонов не осталось; все отправки не дошли — повтор следующим проходом.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Final

import structlog

from hospitality.platform import staff_push, staff_push_journal
from hospitality.platform.staff_auth import StaffAudience
from hospitality.platform.staff_push import PushMessage, StaffPushSubscription
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.web_push import PushDelivery, PushOutcome, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import (
    budgets_push,
    floors,
    lesson_push,
    push_texts,
    sales_push,
)
from hospitality.staff_portal.signal import SignalView, build_signal, signal_context

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PUSH_SWEEP_FAILED: Final = "ERR-PUSH-005"
ERR_PUSH_AUTH_REJECTED: Final = "ERR-PUSH-006"

# Старше получаса уведомление не нужно: заявку видно в кабинете, а лестница
# позвала ресепшен (spec 0050 §6).
PUSH_TTL_SECONDS: Final = 30 * 60
_MAX_PARALLEL_SENDS: Final = 8
# Ответы, которые говорят о подписи сервера, а не о телефоне (ключ VAPID, часы).
_AUTH_STATUSES: Final = frozenset({401, 403})


@dataclass(frozen=True)
class _Call:
    """Пункт сигнала для одного сотрудника: все его ключи сейчас и что слать."""

    keys: frozenset[str]
    message: PushMessage | None
    is_urgent: bool = False
    ttl_seconds: int = PUSH_TTL_SECONDS


@dataclass
class SweepStats:
    delivered: int = 0
    failed: int = 0
    auth_failed: int = 0
    deleted: int = 0
    tenants_failed: int = 0


@dataclass
class _Sender:
    semaphore: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_MAX_PARALLEL_SENDS)
    )
    stats: SweepStats = field(default_factory=SweepStats)


# Сбой, который повторяется каждый проход (раз в 15 с), — ERROR в Sentry один
# раз на эпизод, дальше WARNING: иначе за час простоя — 240 одинаковых событий.
_failing_now: set[str] = set()


def _log_failure(key: str, event: str, **fields: object) -> None:
    if key in _failing_now:
        logger.warning(event, repeated=True, **fields)
        return
    _failing_now.add(key)
    logger.error(event, **fields)


async def run_push_sweep() -> SweepStats:
    """Один проход рассылки по всем отелям; пуш выключен на контуре — ничего."""
    stats = SweepStats()
    if web_push_or_none() is None:
        return stats
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        try:
            tenants = await staff_push_journal.list_push_tenants()
        except Exception:
            _log_failure(
                "tenants",
                "staff_push.sweep_failed",
                error_code=ERR_PUSH_SWEEP_FAILED,
                exc_info=True,
            )
            stats.tenants_failed += 1
            return stats
        _failing_now.discard("tenants")
        sender = _Sender(stats=stats)
        for tenant in tenants:
            key = f"tenant:{tenant.id}"
            try:
                with (
                    structlog.contextvars.bound_contextvars(tenant_id=str(tenant.id)),
                    tenant_context(tenant.id),
                ):
                    await _sweep_tenant(tenant.id, tenant.slug, sender)
            except Exception:
                # Сбой у одного отеля не отменяет рассылку остальным.
                _log_failure(
                    key,
                    "staff_push.sweep_failed",
                    error_code=ERR_PUSH_SWEEP_FAILED,
                    tenant_id=str(tenant.id),
                    exc_info=True,
                )
                stats.tenants_failed += 1
                continue
            _failing_now.discard(key)
        _report(stats)
    return stats


def _report(stats: SweepStats) -> None:
    if stats.failed:
        # Одна строка на проход, а не на отправку (spec 0050 §9).
        logger.warning(
            "staff_push.unavailable",
            error_code=staff_push.ERR_PUSH_UNAVAILABLE,
            failed=stats.failed,
        )
    if stats.auth_failed:
        _log_failure(
            "auth",
            "staff_push.auth_rejected",
            error_code=ERR_PUSH_AUTH_REJECTED,
            failed=stats.auth_failed,
        )
    elif stats.delivered:
        _failing_now.discard("auth")
    if stats.delivered or stats.failed or stats.deleted:
        logger.info(
            "staff_push.sweep_finished",
            delivered=stats.delivered,
            failed=stats.failed,
            deleted=stats.deleted,
        )


async def _sweep_tenant(tenant_id: uuid.UUID, tenant_slug: str, sender: _Sender) -> None:
    recipients, deleted = await staff_push_journal.load_recipients()
    sender.stats.deleted += deleted
    previous = await staff_push_journal.load_announced()
    # Раздача этажей (spec 0053 §4) — часть ключа группы: две горничные одних служб
    # с разными этажами слышат разное.
    tenant_floors = (
        await floors.load_tenant_floors(tenant_id)
        if any(recipient.audience.is_housekeeping for recipient in recipients)
        else floors.TenantFloors()
    )
    groups = {
        recipient.user_id: (
            recipient.audience,
            tenant_floors.routing_for(recipient.audience, recipient.user_id),
        )
        for recipient in recipients
    }
    signals: dict[tuple[StaffAudience, floors.FloorRouting], SignalView] = {}
    for group in groups.values():
        if group not in signals:
            signals[group] = await build_signal(*group)
    lessons = await _lesson_calls(recipients, previous, tenant_id, tenant_slug)
    urls = signal_context(tenant_slug)

    async def announce(recipient: staff_push_journal.PushRecipient) -> frozenset[str]:
        announced = previous.get(recipient.user_id, frozenset())
        calls = _calls(signals[groups[recipient.user_id]], announced, urls)
        lesson = lessons.get(recipient.user_id)
        if lesson is not None:
            ttl = lesson_push.LESSON_PUSH_TTL_SECONDS
            calls.append(_Call(frozenset({lesson.key}), lesson.message, ttl_seconds=ttl))
        return await _announce(recipient, calls, announced, sender)

    results = await asyncio.gather(*(announce(recipient) for recipient in recipients))
    current = {recipient.user_id: keys for recipient, keys in zip(recipients, results, strict=True)}
    await staff_push_journal.save_announced(previous, current)
    await staff_push_journal.mark_primed(
        [row.id for recipient in recipients for row in recipient.subscriptions]
    )
    # Сроки задач «Продаж» (spec 0098 §8): тем же сотрудникам, своим журналом — `pushed_at`.
    await sales_push.announce_sales_tasks(
        recipients, tenant_slug, lambda live, message: _deliver_to_all(live, message, sender)
    )
    # Пороги бюджетов и закупки сверх лимита (spec 0093 §5): свой журнал — `pushed_at` строк.
    await budgets_push.announce_budgets(
        recipients,
        tenant_slug,
        lambda live, message: _deliver_to_all(
            live, message, sender, budgets_push.BUDGET_PUSH_TTL_SECONDS
        ),
    )


async def _lesson_calls(
    recipients: list[staff_push_journal.PushRecipient],
    previous: dict[uuid.UUID, frozenset[str]],
    tenant_id: uuid.UUID,
    tenant_slug: str,
) -> dict[uuid.UUID, lesson_push.LessonCall]:
    """«Урок дня» (spec 0114 §8); его сбой не держит уведомления о заявках."""
    key = f"lesson:{tenant_id}"
    try:
        calls = await lesson_push.lesson_calls(recipients, previous, tenant_id, tenant_slug)
    except Exception:
        _log_failure(
            key, "staff_push.lesson_failed", error_code=ERR_PUSH_SWEEP_FAILED, exc_info=True
        )
        return lesson_push.kept_calls(previous)
    _failing_now.discard(key)
    return calls


def _calls(signal: SignalView, seen: frozenset[str], urls: dict[str, str]) -> list[_Call]:
    """Что зовёт сотрудника и что из этого новое — порядок проверок `signal.js` `compare()`."""
    calls: list[_Call] = []
    for item in signal.unclaimed:
        new_key = f"new:{item.id}:{item.category_id}"
        overdue_key, raised_key = f"overdue:{item.id}", f"raised:{item.id}"
        # Число напоминаний в ключе: каждое новое после подъёма звучит (spec 0070 §5).
        guest_key = f"guest:{item.id}:{item.guest_reminders}"
        keys = {new_key}
        if item.is_overdue:
            keys.add(overdue_key)
        if item.is_raised:
            keys.add(raised_key)
        if item.is_guest_raised:
            keys.add(guest_key)
        message: PushMessage | None = None
        if new_key not in seen:
            message = push_texts.new_request(item, urls["queue_url"])
        elif item.is_guest_raised and guest_key not in seen:
            message = push_texts.guest_reminder(item, urls["queue_url"])
        elif item.is_raised and raised_key not in seen:
            message = push_texts.raised_request(item, urls["queue_url"])
        elif item.is_overdue and overdue_key not in seen:
            message = push_texts.overdue_request(item, urls["queue_url"])
        calls.append(_Call(frozenset(keys), message, is_urgent=item.is_urgent))
    for call in signal.turnovers:
        # У срочного номера в ключе срок: новое время звучит заново (spec 0062 §2).
        key = f"call:{call.journal_key()}"
        message = None if key in seen else push_texts.turnover_call(call, urls["turnovers_url"])
        calls.append(_Call(frozenset({key}), message))
    for stalled in signal.stalled:
        # Ключ — на заявке: закрыли или вернули в очередь — выпадает из журнала,
        # и после нового взятия и нового срока заявка позовёт снова. Поднятая гостем
        # (spec 0070 §5) — ключ с числом напоминаний, как у невзятой.
        stalled_key = f"stalled:{stalled.id}"
        guest_key = f"guest:{stalled.id}:{stalled.guest_reminders}"
        keys = {stalled_key} if stalled.is_stalled else set()
        if stalled.is_guest_raised:
            keys.add(guest_key)
        message = None
        if stalled.is_guest_raised and guest_key not in seen:
            message = push_texts.guest_reminder(stalled, urls["queue_url"])
        elif stalled.is_stalled and stalled_key not in seen:
            message = push_texts.stalled_request(stalled, urls["queue_url"])
        calls.append(_Call(frozenset(keys), message))
    return calls


async def _announce(
    recipient: staff_push_journal.PushRecipient,
    calls: list[_Call],
    announced: frozenset[str],
    sender: _Sender,
) -> frozenset[str]:
    """Разослать новое на телефоны сотрудника; вернуть его журнал после прохода."""
    live = list(recipient.subscriptions)
    keys: set[str] = set()
    for call in calls:
        message = call.message
        if message is not None and not recipient.primed and not call.is_urgent:
            message = None  # первое включение: звучат только срочные
        if message is None or await _deliver_to_all(live, message, sender, call.ttl_seconds):
            keys |= call.keys
        else:
            keys |= call.keys & announced  # не дошло никуда — повтор следующим проходом
    return frozenset(keys)


async def _deliver_to_all(
    live: list[StaffPushSubscription],
    message: PushMessage,
    sender: _Sender,
    ttl_seconds: int = PUSH_TTL_SECONDS,
) -> bool:
    """Отправить на все живые телефоны; True — дошло хоть куда-то или телефонов не осталось.

    Удалённые подписки (`gone`, `rejected`) выпадают из `live`: следующее
    уведомление прохода на них уже не идёт.
    """

    async def send(row: StaffPushSubscription) -> tuple[StaffPushSubscription, PushDelivery]:
        async with sender.semaphore:
            delivery = await staff_push.deliver(
                row, message, ttl_seconds=ttl_seconds, log_failure=False
            )
        return row, delivery

    results = await asyncio.gather(*(send(row) for row in live))
    delivered = False
    failed = False
    for row, delivery in results:
        if delivery.outcome is PushOutcome.DELIVERED:
            delivered = True
            sender.stats.delivered += 1
        elif delivery.outcome is PushOutcome.FAILED:
            failed = True
            sender.stats.failed += 1
            if delivery.status_code in _AUTH_STATUSES:
                sender.stats.auth_failed += 1
        else:
            live.remove(row)
            sender.stats.deleted += 1
    return delivered or not failed
