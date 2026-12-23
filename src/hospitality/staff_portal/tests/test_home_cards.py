"""Раскладка карточек «Обзора» (`home_cards.py`, #1683): кольцо ожидания и доли полосы уборки."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hospitality.staff_portal import home_cards

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
HALF_HOUR = timedelta(minutes=30)


@pytest.mark.parametrize(
    ("age", "deadline", "value", "unit", "share"),
    [
        (timedelta(seconds=20), HALF_HOUR, "<1", "мин", 1),
        (timedelta(minutes=12), HALF_HOUR, "12", "мин", 40),
        (timedelta(minutes=30), HALF_HOUR, "30", "мин", 100),
        (timedelta(hours=5), HALF_HOUR, "5", "ч", 100),
        (timedelta(minutes=12), None, "12", "мин", None),  # срока у отеля нет — без дуги
        (-timedelta(minutes=2), HALF_HOUR, "<1", "мин", 0),  # часы сдвинулись — не минус
    ],
)
def test_wait_ring(
    age: timedelta, deadline: timedelta | None, value: str, unit: str, share: int | None
) -> None:
    ring = home_cards.wait_ring(NOW - age, NOW, deadline)
    assert ring == {"value": value, "unit": unit, "share": share}


def test_stack_fills_the_bar_and_skips_empty_steps() -> None:
    """Пустой шаг доли не получает; доли и просветы вместе — вся полоса."""
    segments = home_cards.stack([("reported", 3), ("inspected", 0), ("ready", 1)])
    assert [segment["tone"] for segment in segments] == ["reported", "ready"]
    first, last = segments
    assert first["x"] == 0 and first["width"] == pytest.approx(3 * last["width"], abs=0.05)
    assert last["x"] + last["width"] == pytest.approx(100, abs=0.05)


def test_stack_of_a_free_board_is_empty() -> None:
    assert home_cards.stack([("reported", 0), ("ready", 0)]) == []
