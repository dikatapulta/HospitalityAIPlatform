"""Строка и таблица проверки сервера после обновления (#1754).

Модуль лёгкий намеренно: его импортирует и часть `--alerter`, которая идёт в контейнере
алертера с пределом памяти 256 МБ, — там нельзя тянуть за собой приложение целиком.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Потолок одной строки: вызов модели — до LLM_MAX_ATTEMPTS попыток по LLM_TIMEOUT_SECONDS.
LINE_TIMEOUT_SECONDS: Final = 120.0


class Status(StrEnum):
    OK = "✓"
    FAIL = "✗"
    OFF = "выключено"


@dataclass(frozen=True)
class Line:
    """Строка таблицы. `detail`: у ✓ — что проверено, у ✗ — причина и шаг, у «выключено» — чем."""

    name: str
    status: Status
    detail: str = ""


def ok(name: str, detail: str) -> Line:
    return Line(name, Status.OK, detail)


def fail(name: str, detail: str) -> Line:
    return Line(name, Status.FAIL, detail)


def off(name: str, detail: str) -> Line:
    return Line(name, Status.OFF, detail)


async def guarded(
    name: str, check: Awaitable[Line | list[Line]], *, timeout: float = LINE_TIMEOUT_SECONDS
) -> list[Line]:
    """Строки одной проверки; упала или зависла — ✗ без текста исключения.

    Текст не печатается: у httpx в нём полный адрес, а в адресе Telegram — токен бота.
    """
    try:
        async with asyncio.timeout(timeout):
            result = await check
    except TimeoutError:
        return [fail(name, f"нет ответа за {timeout:.0f} с")]
    except Exception as exc:
        logger.warning("release_check_line_crashed", line=name, error=type(exc).__name__)
        return [fail(name, f"проверка упала: {type(exc).__name__}")]
    return result if isinstance(result, list) else [result]


def render(title: str, lines: Sequence[Line]) -> str:
    """Таблица для терминала: статус, имя, пояснение; внизу — итог одной строкой."""
    status_width = max(len(status.value) for status in Status)
    name_width = max((len(line.name) for line in lines), default=0)
    rows = [title, ""]
    rows += [
        f"{line.status.value:<{status_width}}  {line.name:<{name_width}}  {line.detail}".rstrip()
        for line in lines
    ]
    failed = sum(line.status is Status.FAIL for line in lines)
    rows.append("")
    rows.append(
        f"Итог: ✗ {failed} — у включённой функции решить откат или починку."
        if failed
        else "Итог: всё включённое работает."
    )
    return "\n".join(rows)


def exit_code(lines: Sequence[Line]) -> int:
    """0 — всё ✓ или выключено; 1 — есть ✗ (issue #1754, п. 5)."""
    return 1 if any(line.status is Status.FAIL for line in lines) else 0
