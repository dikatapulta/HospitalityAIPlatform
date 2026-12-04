"""Определитель языка `shared.language` (#1284, spec 0089 §2): модель из пакета, без сети."""

from __future__ import annotations

import pytest

from hospitality.shared import language


def _top(text: str) -> tuple[str, float]:
    probabilities = language.language_probabilities(text)
    best = max(probabilities, key=probabilities.__getitem__)
    return best, probabilities[best]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Lo siento, no puedo gestionar esa solicitud directamente.", "es"),
        ("Rất vui vì khăn đã đến với bạn!", "vi"),
        ("Breakfast is from 07:00 to 10:30 on the second floor.", "en"),
        ("Kahvaltı saat yedide başlıyor, ikinci katta.", "tr"),
    ],
)
def test_detects_the_language_of_a_reply(text: str, expected: str) -> None:
    best, probability = _top(text)
    assert best == expected
    assert probability >= 0.5


def test_probabilities_sum_to_one_without_label_prefix() -> None:
    """Языки с ненулевой вероятностью; языка нет в словаре — его вероятность 0."""
    probabilities = language.language_probabilities("Is the pool open today?")
    assert 0 < len(probabilities) <= 176
    assert sum(probabilities.values()) == pytest.approx(1.0, abs=0.01)
    assert all(not code.startswith("__label__") for code in probabilities)


def test_line_breaks_do_not_break_the_model() -> None:
    """fastText читает одну строку: «\\n» внутри ответа — пробел, а не ValueError."""
    assert _top("Lo siento.\nNo puedo gestionar\r\nesa solicitud.")[0] == "es"


def test_model_ships_inside_the_package() -> None:
    assert language.MODEL_PATH.is_file()
    assert language.MODEL_PATH.with_name("LICENSE.txt").is_file()
