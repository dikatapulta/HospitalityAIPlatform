"""Выкатка не убивает ход гостя на середине (#1695, ревью PR #1006).

`docker stop` даёт процессу `stop_grace_period` (по умолчанию 10 с), затем SIGKILL.
uvicorn по SIGTERM дожидается открытых запросов, но ход гостя идёт до
`GUEST_TURN_DEADLINE_SECONDS`: убитый ход записал входящее без реплики, и повтор
гостя с тем же `client_message_id` получает `duplicate` — гость без ответа.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from hospitality.channels.common.guest_turn import GUEST_TURN_DEADLINE_SECONDS

_COMPOSE: dict[str, Any] = yaml.safe_load(
    (Path(__file__).resolve().parent.parent / "ops/deploy/docker-compose.staging.yml").read_text(
        encoding="utf-8"
    )
)
# Сверх потолка хода — запись реплики и ответ канала.
_MARGIN_SECONDS = 10.0


def test_app_outlives_the_longest_guest_turn_on_stop() -> None:
    grace = str(_COMPOSE["services"]["app"].get("stop_grace_period", "10s"))
    match = re.fullmatch(r"(\d+)s", grace)
    assert match, f"stop_grace_period {grace!r} — вида 40s"
    assert float(match.group(1)) >= GUEST_TURN_DEADLINE_SECONDS + _MARGIN_SECONDS
