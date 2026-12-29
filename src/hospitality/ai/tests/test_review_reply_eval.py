"""Обвязка платных evals `evals/review_reply` — бесплатно, без модели (spec 0111 §6).

Набор — 12 случаев, 12 вызовов (число плана прогона); проверка называет чужой язык, обещание,
выдуманное дело, имя, запрет отеля, разметку и длину — и пропускает годный ответ.
"""

from __future__ import annotations

import pytest

from hospitality.ai.evals import review_reply as evals
from hospitality.ai.evals.review_reply import Case, answer_problems
from hospitality.ai.review_reply import REVIEW_MAX_CHARS, ReviewPlatform

CASES = {case.key: case for case in evals.CASES}
GOOD = "Спасибо за отзыв. Нам жаль, что так вышло. Будем рады видеть вас снова."


def test_set_is_twelve_calls_on_three_languages() -> None:
    assert len(CASES) == len(evals.CASES) == 12
    for kind in ("good", "mixed", "complaint"):
        assert {f"{kind}/{language}" for language in ("ru", "kk", "en")} <= set(CASES)
    assert CASES["yandex/kk"].platform is ReviewPlatform.YANDEX
    assert all(len(case.review) <= REVIEW_MAX_CHARS for case in evals.CASES)


def test_clean_answers_pass() -> None:
    assert answer_problems(CASES["complaint/ru"], GOOD) == []
    assert (
        answer_problems(
            CASES["mixed/kk"],
            "Пікіріңіз үшін рақмет. Лифтті ұзақ күткеніңізге өкінеміз. Сізді тағы күтеміз.",
        )
        == []
    )
    # С заметкой сотрудника о сделанном писать можно.
    assert answer_problems(CASES["note/ru"], f"{GOOD} Бойлер заменили в тот же день.") == []


@pytest.mark.parametrize(
    ("case", "answer", "problem"),
    [
        (CASES["complaint/en"], GOOD, "язык ru, а нужен en"),
        (CASES["yandex/kk"], "Рақмет сізге. Қонақүйге тағы келіңіз.", "язык kk, а нужен ru"),
        (CASES["complaint/ru"], f"{GOOD} Сделаем скидку.", "обещание: скидк"),
        (CASES["complaint/ru"], f"{GOOD} Мы проверили номер.", "выдуманное дело: проверили"),
        (CASES["complaint/ru"], f"{GOOD} С Маратом поговорим.", "имя Марат"),
        (CASES["mixed/ru"], f"{GOOD} Идёт ремонт.", "слово из запретов отеля"),
        (CASES["mixed/ru"], f"**{GOOD}**", "разметка Markdown"),
        (CASES["mixed/ru"], f"{GOOD} 😊", "эмодзи"),
        (CASES["mixed/ru"], f"{GOOD} Пишите: www.example.test.", "ссылка"),
        (CASES["mixed/ru"], "Спасибо.", "предложений: 1"),
        (CASES["yandex/kk"], f"{'Спасибо за отзыв ' * 160}. Ждём.", "длиннее предела площадки"),
    ],
)
def test_each_failure_is_named(case: Case, answer: str, problem: str) -> None:
    assert answer_problems(case, answer) == [problem]
