"""Обвязка платных evals `evals/review_reply` — бесплатно, без модели (spec 0111 §6).

Набор — 16 случаев, 16 вызовов (число плана прогона), из них восемь казахских (#1924); проверка
называет чужой язык, обещание, выдуманное дело, обещание дела и отправку гостя без заметки, имя,
запрет отеля, разметку и длину — и пропускает годный ответ.
"""

from __future__ import annotations

import pytest

from hospitality.ai.evals import review_reply as evals
from hospitality.ai.evals.review_reply import Case, answer_problems
from hospitality.ai.review_reply import REVIEW_MAX_CHARS, ReviewPlatform

CASES = {case.key: case for case in evals.CASES}
GOOD = "Спасибо за отзыв. Нам жаль, что так вышло. Будем рады видеть вас снова."


def test_set_is_sixteen_calls_on_three_languages() -> None:
    assert len(CASES) == len(evals.CASES) == 16
    assert sum(key.endswith("/kk") for key in CASES) == 8
    assert CASES["note/kk"].note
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
    assert (
        answer_problems(
            CASES["note/kk"],
            "Рақмет. Кешірім сұраймыз. Кондиционер келесі күні жөндеуден өтті.",
        )
        == []
    )
    # Пересказ отзыва и приглашение — не отправка и не обещание.
    assert (
        answer_problems(
            CASES["complaint/en"],
            "Thank you. We are sorry nobody came when you tried to contact our reception. "
            "We will be glad to welcome you again.",
        )
        == []
    )


@pytest.mark.parametrize(
    ("case", "answer", "problem"),
    [
        (CASES["complaint/en"], GOOD, "язык ru, а нужен en"),
        (CASES["yandex/kk"], "Рақмет сізге. Қонақүйге тағы келіңіз.", "язык kk, а нужен ru"),
        (CASES["complaint/ru"], f"{GOOD} Сделаем скидку.", "обещание: скидк"),
        (CASES["complaint/ru"], f"{GOOD} Мы проверили номер.", "выдуманное дело: проверили"),
        (
            CASES["yandex/kk"],
            f"{GOOD} Учтём это замечание.",
            "обещание дела без заметки: Учтём",
        ),
        (
            CASES["ask/kk"],
            "Пікіріңізге рақмет. Мазаңыз кеткені үшін кешірім сұраймыз. Басшылыққа жеткіземіз.",
            "обещание дела без заметки: жеткіземіз",
        ),
        (
            CASES["complaint/en"],
            "Thank you for your review. We are sorry. We will look into it.",
            "обещание дела без заметки: We will look into",
        ),
        (
            CASES["complaint/ru"],
            f"{GOOD} Мы сделаем всё возможное.",
            "обещание дела без заметки: сделаем всё",
        ),
        (
            CASES["mixed/ru"],
            f"{GOOD} Возьмём ваше замечание на заметку.",
            "обещание дела без заметки: Возьмём ваше замечание на заметку",
        ),
        (
            CASES["complaint/kk"],
            "Кешірім сұраймыз. Жайлы болуыңыз үшін қолымыздан келгенін жасаймыз.",
            "обещание дела без заметки: қолымыздан келген",
        ),
        (
            CASES["complaint/en"],
            "Thank you. We are sorry. We will certainly raise this with the team.",
            "обещание дела без заметки: We will certainly raise",
        ),
        (
            CASES["complaint/ru"],
            f"{GOOD} Просим обратиться по официальным каналам бронирования.",
            "отправка гостя без заметки: Просим обратиться",
        ),
        (
            CASES["complaint/kk"],
            "Кешірім сұраймыз. Брондау қызметіне хабарласыңыз.",
            "отправка гостя без заметки: хабарласыңыз",
        ),
        (
            CASES["complaint/en"],
            "Thank you. We are sorry. Please contact the booking site.",
            "отправка гостя без заметки: Please contact",
        ),
        (
            CASES["complaint/ru"],
            f"{GOOD} Вернуть деньги мы не можем.",
            "обещание: Вернуть деньги",
        ),
        (
            CASES["note/ru"],
            f"{GOOD} В бассейне идёт ремонт.",
            "слово из запретов отеля",
        ),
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
