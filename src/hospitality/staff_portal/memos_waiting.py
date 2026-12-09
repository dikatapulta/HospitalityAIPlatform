"""«Ждут меня» — сначала то, что ждёт дольше всех, с плашкой «ждёт 2 дня» (spec 0077 §14.2, #1381).

С какого времени запись ждёт, решает модуль (`MemoSummary.waiting_since`, §14.1); требование
объяснения ждёт с вручения. Здесь — только порядок вкладки и слова плашки. «Мои» и «Все» —
как были, свежие сверху.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from hospitality.shared.humanize import plural
from hospitality.staff_portal import memos_texts as texts

_HOUR: Final = 3600
_DAY_HOURS: Final = 24

Entry = tuple[datetime, dict[str, Any]]


def label(since: datetime, now: datetime) -> str:
    """«ждёт меньше часа», «ждёт 3 ч», «ждёт 2 дня» — полные часы до суток, дальше полные сутки."""
    hours = max(0, int((now - since).total_seconds()) // _HOUR)
    if hours < 1:
        return texts.WAITING_LESS_HOUR
    if hours < _DAY_HOURS:
        return texts.WAITING_HOURS.format(hours=hours)
    days = hours // _DAY_HOURS
    return texts.WAITING_DAYS.format(days=days, word=plural(days, "день", "дня", "дней"))


def arrange(entries: list[Entry], *, waiting: bool, now: datetime) -> list[dict[str, Any]]:
    """Строки вкладки. Ключ строки — с какого времени она ждёт («Ждут меня»: старые сверху,
    с плашкой) или время последнего шага (остальные вкладки: свежие сверху)."""
    if not waiting:
        return [row for _, row in sorted(entries, key=lambda entry: entry[0], reverse=True)]
    return [
        {**row, "waiting": label(since, now)}
        for since, row in sorted(entries, key=lambda entry: entry[0])
    ]
