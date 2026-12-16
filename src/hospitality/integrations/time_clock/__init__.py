"""Адаптеры порта источника отметок табеля (spec 0096 §3, ADR-028) и выбор адаптера."""

from __future__ import annotations

from hospitality.integrations.time_clock.fake import FakeTimeClockAdapter
from hospitality.integrations.time_clock.punch_file import PunchFileTimeClockAdapter
from hospitality.shared.config import Settings
from hospitality.shared.ports.time_clock import TimeClockPort

__all__ = ["FakeTimeClockAdapter", "PunchFileTimeClockAdapter", "build_time_clock"]


def build_time_clock(settings: Settings) -> TimeClockPort:
    """Адаптер по `TIME_CLOCK_BACKEND` — зовёт только composition root.

    `zk_pull` (#1480) добавится сюда строкой.
    """
    match settings.time_clock_backend:
        case "fake":
            return FakeTimeClockAdapter()
        case "punch_file":
            return PunchFileTimeClockAdapter()
