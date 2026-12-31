"""Места на приём формы жалобы: отправок с фото в памяти — не больше трёх разом (#1954).

Лимиты формы считают отправки за час и за сутки, а не те, чьё тело читается сейчас. Поэтому тело
с фото читают, заняв место процесса; канон — `modules/feedback/slots.py`. Место держат, пока байты
фото в памяти: до их сохранения. Дело пишется уже без него — у записи дел свои места.

Тело не больше `LIGHT_BODY_BYTES` — жалоба без фото — места не ждёт: памяти оно не занимает, а
словам гостя незачем стоять за чужими снимками.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from hospitality.modules.feedback import api as feedback_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Три тела по 16 МБ (`form.MAX_BODY_BYTES`) из памяти контейнера app. Песочница всё равно
# проверяет по два файла разом, поэтому больше мест скорости почти не дают.
PHOTO_SLOTS: Final = 3
# Страница ждёт ответа 90 секунд (`assets/form.js`): десять на место, шестьдесят на тело, остальное
# — на проверку фото и запись дела.
WAIT_SECONDS: Final = 10.0
BODY_SECONDS: Final = 60.0
# 4000 знаков текста по четыре байта, контакт и разметка — с запасом втрое.
LIGHT_BODY_BYTES: Final = 64 * 1024

_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = _semaphores[loop] = asyncio.Semaphore(PHOTO_SLOTS)
    return semaphore


@asynccontextmanager
async def photo_slot() -> AsyncIterator[None]:
    """Занять место на время блока; не дождался — ERR-COMPLAINT-007."""
    semaphore = _semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=WAIT_SECONDS)
    except TimeoutError:
        raise busy("no_slot") from None
    try:
        yield
    finally:
        semaphore.release()


def busy(reason: str) -> AppError:
    """Отказ «не приняли, повторите» — с записью в лог, чего не дождались."""
    logger.warning(
        "complaint_form_busy", error_code=feedback_api.ERR_COMPLAINT_FORM_BUSY, reason=reason
    )
    return AppError(
        code=feedback_api.ERR_COMPLAINT_FORM_BUSY,
        message="The form is busy — nothing was saved, try again",
        status_code=503,
    )
