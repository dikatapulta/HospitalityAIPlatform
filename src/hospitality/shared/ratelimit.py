"""CANONICAL: счётчик rate-limit в Redis (issue #41, spec 0023, FOUNDATION §6, P-12).

Канон rate-limit'а платформы и канон подключения к Redis
(`create_redis_client`); второй потребитель Redis — замок по ключу
(`redis_lock.py`, issue #91) — берёт подключение отсюда. Fixed-window: ключ содержит номер окна
(`bucket = time // window`), поэтому смена окна сама «обнуляет» счёт, а гонка
между INCR и EXPIRE безвредна (EXPIRE — только гигиена мусорных ключей).
Известный компромисс fixed-window — всплеск до 2N на границе окон — принят
осознанно (spec 0023): точность не цель, потолок расхода держит бюджет
тенанта (ERR-AI-002).

Три операции над одним счётчиком: `consume_rate_limit` учитывает событие и
решает, `peek_rate_limit` только спрашивает остаток — для лимитов, где событие
учитывается по исходу после записи (выпуск приглашений, `staff_invite_limit`), —
а `refund_rate_limit` возвращает учтённое: резерв до исхода и возврат после
него держит параллельную пачку там, где пара «спросить — списать» её пропускает
(вход в кабинет, issue #207 и #1133).

Fail-open: недоступный Redis разрешает вызов (`allowed=True, available=False`)
с WARNING `rate_limit_backend_unavailable`. Отказ в обслуживании хуже
перерасхода: fail-closed превратил бы упавший Redis в отключение диалога всем
гостям всех тенантов, а перерасход и так ограничен сверху дневным бюджетом
LLM (ERR-AI-002). Обоснование — spec 0023, раздел 2.

Счётчик стоит на горячем пути диалога, поэтому таймаут операций короткий
(1 секунда) и ретраев нет — при недоступном Redis гость не ждёт.
"""

from __future__ import annotations

import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

import redis.asyncio as redis

from hospitality.shared.config import get_settings
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Короткий таймаут: лимитер не имеет права заметно задерживать ответ гостю,
# fail-open срабатывает не позже чем через секунду.
_OPERATION_TIMEOUT_SECONDS = 1.0


class RateLimitRedis(Protocol):
    """Подмножество `redis.asyncio.Redis`, нужное счётчику.

    Протокол — точка подмены в тестах (тот же приём, что порт `sender`/`provider`
    в канале): CI гоняет юнит-тесты без живого Redis.
    """

    def get(self, name: str) -> Any: ...

    def incr(self, name: str, amount: int = 1) -> Any: ...

    def expire(self, name: str, time: int) -> Any: ...


@dataclass(frozen=True)
class RateLimitDecision:
    """Итог одного `consume_rate_limit`: пропускать ли и что случилось со счётом."""

    allowed: bool
    count: int  # номер этого вызова в окне; 0 — Redis недоступен (fail-open)
    limit: int
    available: bool  # False — решение принято fail-open'ом, а не счётом

    @property
    def first_rejection(self) -> bool:
        """Первое превышение в окне — момент для единственного ответа-отказа.

        Дальнейшие отклонения в том же окне вызывающий код гасит молча, иначе
        спам в N сообщений породил бы N ответов-отказов (spec 0023, раздел 3).
        """
        return self.count == self.limit + 1


def create_redis_client() -> redis.Redis:
    """Клиент Redis из настроек окружения — на один вызов, как `health.check_redis`.

    Намеренно НЕ синглтон (в отличие от `get_engine`): пул redis-py привязан к
    event loop'у, где создан, — закэшированный клиент ломается при нескольких
    loop'ах на процесс (каждый тест pytest-asyncio живёт в своём). Цена —
    TCP-connect на вызов; при частоте сообщений гостя это незаметно, а первый
    же более горячий потребитель заберёт себе loop-безопасный пул отдельной
    задачей.
    """
    return redis.from_url(
        get_settings().redis_dsn,
        socket_connect_timeout=_OPERATION_TIMEOUT_SECONDS,
        socket_timeout=_OPERATION_TIMEOUT_SECONDS,
    )


def _window_key(scope: str, key: str, *, window_seconds: int, now: float | None) -> str:
    bucket = int((now if now is not None else time.time()) // window_seconds)
    return f"ratelimit:{scope}:{window_seconds}:{key}:{bucket}"


async def peek_rate_limit(
    scope: str,
    key: str,
    *,
    limit: int,
    window_seconds: int,
    client: RateLimitRedis | None = None,
    now: float | None = None,
) -> RateLimitDecision:
    """Узнать, остался ли бюджет, НЕ тратя его (issue #207).

    Пара к `consume_rate_limit` для лимитов, где событие учитывается по
    ИСХОДУ, а не по факту попытки: выпуск приглашений тратит бюджет только
    записью (`staff_invite_limit`). Ключ, окно и fail-open — те же. Где
    параллельная пачка сверх лимита недопустима, — резерв `consume_rate_limit`
    и `refund_rate_limit` при исходе, который не тратит (вход в кабинет).

    `count` — сколько событий уже учтено в окне, поэтому `allowed` про
    СЛЕДУЮЩЕЕ событие: `count < limit`. Проверка и последующая запись не
    атомарны — параллельные попытки могут проскочить сверх лимита; это тот
    же осознанный компромисс, что всплеск 2N на границе окон (spec 0023):
    потолок нужен против перебора, а не против точного счёта.
    """
    own_client: redis.Redis | None = None
    if client is None:
        client = own_client = create_redis_client()
    redis_key = _window_key(scope, key, window_seconds=window_seconds, now=now)
    try:
        raw = await client.get(redis_key)
    except (OSError, redis.RedisError, TimeoutError):
        logger.warning("rate_limit_backend_unavailable", scope=scope, exc_info=True)
        return RateLimitDecision(allowed=True, count=0, limit=limit, available=False)
    finally:
        if own_client is not None:
            with suppress(Exception):
                await own_client.aclose()
    count = int(raw) if raw is not None else 0
    return RateLimitDecision(allowed=count < limit, count=count, limit=limit, available=True)


async def consume_rate_limit(
    scope: str,
    key: str,
    *,
    limit: int,
    window_seconds: int,
    amount: int = 1,
    client: RateLimitRedis | None = None,
    now: float | None = None,
) -> RateLimitDecision:
    """Учесть событие и решить, укладывается ли оно в лимит окна (канон, P-12).

    `scope` — имя лимита (часть ключа, логов и метрик), `key` — чей лимит;
    для тенантных данных ключ обязан начинаться с tenant_id (P-4: у Redis нет
    RLS, изоляция тенантов держится только дисциплиной ключей). `amount` — вес
    события, когда считаются не штуки, а объём (деньги чата в микродолларах,
    spec 0023 §5); `first_rejection` осмыслен только при `amount=1`. `client`
    переопределяется только в тестах; `now` — ещё и резервом, который потом
    возвращают (`refund_rate_limit` с тем же `now` попадает в то же окно).
    """
    own_client: redis.Redis | None = None
    if client is None:
        client = own_client = create_redis_client()
    redis_key = _window_key(scope, key, window_seconds=window_seconds, now=now)
    try:
        count = int(await client.incr(redis_key, amount))
        if count == amount:
            # Гигиена: ключ прошлых окон никому не нужен. Потерянный EXPIRE
            # (упали между командами) не влияет на счёт — окно живёт в bucket.
            await client.expire(redis_key, window_seconds * 2)
    except (OSError, redis.RedisError, TimeoutError):
        logger.warning("rate_limit_backend_unavailable", scope=scope, exc_info=True)
        return RateLimitDecision(allowed=True, count=0, limit=limit, available=False)
    finally:
        if own_client is not None:
            with suppress(Exception):
                # Закрытие соединения не имеет права ломать ход гостя.
                await own_client.aclose()
    return RateLimitDecision(allowed=count <= limit, count=count, limit=limit, available=True)


async def refund_rate_limit(
    scope: str,
    key: str,
    *,
    window_seconds: int,
    now: float,
    amount: int = 1,
    client: RateLimitRedis | None = None,
) -> None:
    """Вернуть событие, учтённое `consume_rate_limit` с тем же `now` (issue #1133).

    Резерв до исхода и возврат, если исход бюджет не тратит: так параллельная
    пачка упирается в лимит уже на резерве, а успех по-прежнему бесплатен.
    `now` — тот, что получил резерв: возврат обязан попасть в его окно, иначе
    на границе окон он подарил бы попытку следующему. Fail-open: недоступный
    Redis — WARNING и ничего; резерв, который вернуть не удалось, остаётся
    списанием — ошибка в осторожную сторону.
    """
    own_client: redis.Redis | None = None
    if client is None:
        client = own_client = create_redis_client()
    redis_key = _window_key(scope, key, window_seconds=window_seconds, now=now)
    try:
        if int(await client.incr(redis_key, -amount)) == -amount:
            # Ключ пропал между резервом и возвратом (рестарт Redis): INCRBY создал его
            # заново без срока — тот же срок, что у резерва, иначе он жил бы вечно.
            await client.expire(redis_key, window_seconds * 2)
    except (OSError, redis.RedisError, TimeoutError):
        logger.warning("rate_limit_backend_unavailable", scope=scope, exc_info=True)
    finally:
        if own_client is not None:
            with suppress(Exception):
                await own_client.aclose()
