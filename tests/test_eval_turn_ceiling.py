"""Потолок хода в платном наборе `multi_need` — тот же, что у канала (spec 0055).

`ai/evals` не видит `channels/` (контракт слоёв), поэтому число в наборе — копия.
Здесь видны оба слоя: копия, разошедшаяся с каналом, — красный тест, а не платный
прогон, который молча мерит старый потолок (ревью PR #1312).
"""

from __future__ import annotations

from hospitality.ai.evals import multi_need
from hospitality.channels.common import guest_turn


def test_multi_need_measures_the_channel_turn_ceiling() -> None:
    assert multi_need.GUEST_TURN_SECONDS == guest_turn.GUEST_TURN_DEADLINE_SECONDS
