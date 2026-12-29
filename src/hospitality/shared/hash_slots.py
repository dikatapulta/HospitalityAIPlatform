"""Места для дорогих хэшей: argon2 пароля и bcrypt кода — не больше двух разом (#1765).

Хэш пароля и кода считается в потоке (`asyncio.to_thread`), а общий пул потоков
не знает предела памяти и процессора контейнера: argon2 по умолчанию берёт 64 МБ,
bcrypt — около четверти секунды ядра. Поэтому у каждого вида хэша — семафор процесса
на `*_CONCURRENCY` мест (канон — `platform/file_sandbox.py`): память и процессор хэшей
ограничены, а ждущий места запрос ничего не держит.
Не дождался места за `WAIT_SECONDS` — `HashBusyError` (ERR-PLATFORM-015, 429):
очередь без конца хуже отказа, а повтор через минуту пройдёт.

Как пользоваться:
- `run_hash(kind, func, *args)` — единственный путь к дорогому хэшу: место, поток, ответ;
- `hash_slot(kind)` — место заранее. Дверь, у которой хэш стоит внутри транзакции
  (вход сотрудника), берёт его ДО `session_scope`: иначе ожидание места держит
  соединение пула. Внутри занятого места `run_hash` того же вида второго не ждёт:
  место помнит свою задачу (`ContextVar`). Задача, порождённая внутри места
  (`asyncio.gather`), — уже другая задача и ждёт своего места, как любой запрос.
"""

from __future__ import annotations

import asyncio
import enum
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, Final

from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_hash_busy

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_HASH_BUSY: Final = "ERR-PLATFORM-015"

# Мест на процесс: 2 × 64 МБ argon2 вместо до двадцати разом; при `cpus: 1` больше
# двух мест скорости не прибавляют, а память и процессор у ответов чата отнимают.
ARGON2_CONCURRENCY = 2
BCRYPT_CONCURRENCY = 2
# Ожидание места: волна обычных входов (смена, групповой заезд) успевает с запасом —
# хэш стоит десятые доли секунды, за 10 с проходят десятки.
WAIT_SECONDS = 10.0


class HashKind(enum.StrEnum):
    ARGON2 = "argon2"
    BCRYPT = "bcrypt"


class HashBusyError(AppError):
    """Место не освободилось за `WAIT_SECONDS`: хэш не считался, повторить позже.

    Отдельный класс — чтобы канал поймал именно этот отказ и сказал его своим текстом
    (страница гостя — трёхъязычно, чат — на языке гостя), а не английским `message`."""

    def __init__(self) -> None:
        super().__init__(
            code=ERR_HASH_BUSY,
            message="Too many sign-ins right now — try again in a minute",
            status_code=429,
        )


_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[HashKind, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()
# Занятые места: (вид, задача-владелец). Контекст копируется в дочерние задачи, а
# владелец остаётся прежним — дочерняя задача своим местом его не считает.
_held: ContextVar[frozenset[tuple[HashKind, asyncio.Task[Any] | None]]] = ContextVar(
    "hash_slots_held", default=frozenset()
)


def _semaphore(kind: HashKind) -> asyncio.Semaphore:
    per_loop = _semaphores.setdefault(asyncio.get_running_loop(), {})
    semaphore = per_loop.get(kind)
    if semaphore is None:
        size = ARGON2_CONCURRENCY if kind is HashKind.ARGON2 else BCRYPT_CONCURRENCY
        semaphore = per_loop[kind] = asyncio.Semaphore(size)
    return semaphore


@asynccontextmanager
async def hash_slot(kind: HashKind) -> AsyncIterator[None]:
    """Занять место хэша `kind` на время блока; не дождался — `HashBusyError`."""
    held = _held.get()
    mine = (kind, asyncio.current_task())
    if mine in held:
        yield
        return
    semaphore = _semaphore(kind)
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=WAIT_SECONDS)
    except TimeoutError:
        logger.warning("hash_slot_busy", kind=kind.value, error_code=ERR_HASH_BUSY)
        record_hash_busy(kind.value)
        raise HashBusyError() from None
    token = _held.set(held | {mine})
    try:
        yield
    finally:
        _held.reset(token)
        semaphore.release()


async def run_hash[**P, T](
    kind: HashKind, func: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """`func(*args)` в потоке, заняв место `kind` (или внутри уже занятого)."""
    async with hash_slot(kind):
        return await asyncio.to_thread(func, *args, **kwargs)
