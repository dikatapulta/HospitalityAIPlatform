"""«Ждут меня» по возрасту (spec 0077 §14.2, #1381): плашка «ждёт …» и порядок вкладки."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hospitality.staff_portal import memos_waiting

NOW = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(0), "ждёт меньше часа"),
        (timedelta(minutes=59, seconds=59), "ждёт меньше часа"),
        (timedelta(hours=1), "ждёт 1 ч"),
        (timedelta(hours=23, minutes=59), "ждёт 23 ч"),
        (timedelta(hours=24), "ждёт 1 день"),
        (timedelta(days=2, hours=23), "ждёт 2 дня"),
        (timedelta(days=5), "ждёт 5 дней"),
        (timedelta(days=11), "ждёт 11 дней"),
        (timedelta(days=21), "ждёт 21 день"),
        (-timedelta(minutes=5), "ждёт меньше часа"),  # часы сервера сдвинулись — не минус
    ],
)
def test_label(age: timedelta, expected: str) -> None:
    assert memos_waiting.label(NOW - age, NOW) == expected


def test_waiting_tab_oldest_first_with_badge_other_tabs_newest_first() -> None:
    """Записки и требование вперемешку: в «Ждут меня» сверху то, что ждёт дольше всех."""
    entries = [
        (NOW - timedelta(hours=3), {"number": "СЗ-2026/3"}),
        (NOW - timedelta(days=2), {"number": "СЗ-2026/1"}),
        (NOW - timedelta(days=1, hours=1), {"number": "Требование"}),
    ]
    waiting = memos_waiting.arrange(list(entries), waiting=True, now=NOW)
    assert [(row["number"], row["waiting"]) for row in waiting] == [
        ("СЗ-2026/1", "ждёт 2 дня"),
        ("Требование", "ждёт 1 день"),
        ("СЗ-2026/3", "ждёт 3 ч"),
    ]
    mine = memos_waiting.arrange(list(entries), waiting=False, now=NOW)
    assert [row["number"] for row in mine] == ["СЗ-2026/3", "Требование", "СЗ-2026/1"]
    assert all("waiting" not in row for row in mine)
