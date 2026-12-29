"""Кэш статики с версией в адресе (#1709): «навсегда» — только верной версии.

Адрес статики несёт версию содержимого (`?v=<хэш>`), и ответ с ней кэшируется на год
(`immutable`) — у браузера и у Cloudflare. Маршрут же отдаёт тот файл, что выложен сейчас.
Адрес с ещё не выложенной версией (ревью запросило новую страницу до выкладки) получил бы
под `immutable` старый файл, и год под новым адресом жил бы старый вид: 23.12 так staging
после #1685 показывал прежнее оформление. Поэтому чужая версия или её отсутствие —
`no-store`: файл тот же, ответ по-прежнему 200, но не запоминается.
"""

from __future__ import annotations

from typing import Final

IMMUTABLE: Final = "public, max-age=31536000, immutable"
NO_STORE: Final = "no-store"


def versioned_cache_control(requested: str | None, version: str) -> str:
    """`Cache-Control` ответа статики: `immutable` — только когда `?v=` равен версии файла."""
    return IMMUTABLE if requested == version else NO_STORE
