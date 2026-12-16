"""Адаптеры порта источника отметок табеля (spec 0096 §3, ADR-028) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.time_clock.fake import FakeTimeClockAdapter
from hospitality.shared.config import Settings
from hospitality.shared.ports.time_clock import TimeClockPort

__all__ = ["FakeTimeClockAdapter", "build_time_clock"]


def build_time_clock(settings: Settings) -> TimeClockPort:
    """Адаптер по `TIME_CLOCK_BACKEND` — зовёт только composition root.

    Пока адаптер один — Fake; живые (`punch_file`, `zk_pull`) добавятся сюда строкой.
    """
    match settings.time_clock_backend:
        case "fake":
            return FakeTimeClockAdapter()
