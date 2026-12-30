"""Места для записи дел и оценок: не больше двух разом на процесс (#1946).

Запись дела, действие с ним и оценка держат свою транзакцию — строку под блокировкой — и
внутри зовут `requests_api`, а та берёт из пула второе соединение, палец вниз — и третье.
Пул один на весь процесс, поэтому таких записей разом — не больше `FEEDBACK_SLOTS`; канон —
`shared/hash_slots.py`. Место занимают до первой сессии: ждущий соединения не держит.

`@feedback_slot()` стоит на каждой функции `api.py`, которая берёт строку дела или оценки под
блокировку. Внутри занятого места второго не ждут: палец вниз сам зовёт `open_complaint`.
Не дождался за `WAIT_SECONDS` — ERR-FEEDBACK-006 (503): ничего не записано, повтор пройдёт.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, Final

from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_FEEDBACK_BUSY: Final = "ERR-FEEDBACK-006"

# До трёх соединений на место — шесть из пятнадцати у пула: остальные девять — чату, кабинету
# и входу. Больше мест скорости не дают: дела одного отеля и так пишутся по очереди.
FEEDBACK_SLOTS = 2
# Одна запись — десятки миллисекунд: за это время проходят сотни.
WAIT_SECONDS = 10.0

_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)
# Задача, занявшая место: контекст копируется в дочерние задачи, а место — её одной.
_holder: ContextVar[asyncio.Task[Any] | None] = ContextVar("feedback_slot_holder", default=None)


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = _semaphores[loop] = asyncio.Semaphore(FEEDBACK_SLOTS)
    return semaphore


@asynccontextmanager
async def feedback_slot() -> AsyncIterator[None]:
    """Занять место на время блока или функции; не дождался — ERR-FEEDBACK-006."""
    task = asyncio.current_task()
    if _holder.get() is task:
        yield
        return
    semaphore = _semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=WAIT_SECONDS)
    except TimeoutError:
        logger.warning("feedback_slot_busy", error_code=ERR_FEEDBACK_BUSY)
        raise AppError(
            code=ERR_FEEDBACK_BUSY, message="Too many at once — try again", status_code=503
        ) from None
    token = _holder.set(task)
    try:
        yield
    finally:
        _holder.reset(token)
        semaphore.release()
