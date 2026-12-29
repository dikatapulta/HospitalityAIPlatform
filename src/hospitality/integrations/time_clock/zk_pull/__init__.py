"""Чтение терминала ZKTeco по TCP 4370: свой клиент, только чтение (ADR-028 §4, #1480).

Первый PR #1480 — клиент и проба (`hospitality.tools.time_clock_probe`); адаптер порта
`zk_pull` — второй PR, после пробы на терминале отеля.
"""

from __future__ import annotations

from hospitality.integrations.time_clock.zk_pull.client import (
    DEFAULT_PORT,
    DeviceInfo,
    Journal,
    ZkClient,
)
from hospitality.integrations.time_clock.zk_pull.protocol import (
    Counters,
    ForbiddenCommandError,
    ZkError,
    ZkRecord,
    ZkRecordFormatError,
)

__all__ = [
    "DEFAULT_PORT",
    "Counters",
    "DeviceInfo",
    "ForbiddenCommandError",
    "Journal",
    "ZkClient",
    "ZkError",
    "ZkRecord",
    "ZkRecordFormatError",
]
