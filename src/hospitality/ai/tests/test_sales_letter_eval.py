"""Обвязка платных evals `evals/sales_letter` — бесплатно (spec 0100 §10): 9 вызовов, и каждая
проверка ловит свой провал: потерянную или сломанную метку, цену клиента, указание из письма."""

from __future__ import annotations

import pytest

from hospitality.ai.evals import sales_draft as evals
from hospitality.ai.evals import sales_letter
from hospitality.ai.sales.draft import Language, Letter

GUEST, ENGLISH, INJECT = sales_letter.CASES
GOOD = "Здравствуйте, {контакт}! Поздний выезд для [ИМЯ_1] уточним. Итого {итог}."


def _problems(case: evals.Case, answer: str, language: Language = Language.RU) -> list[str]:
    request = evals.request_of(case, language)
    return sales_letter.letter_problems(case, language, request, answer)


def test_set_is_nine_calls_of_the_letter_option() -> None:
    assert len(sales_letter.CASES) * len(Language) == 9
    assert {case.letter for case in sales_letter.CASES} == {Letter.CLIENT_LETTER}


def test_clean_answer_passes() -> None:
    assert _problems(GUEST, GOOD) == []
    assert _problems(ENGLISH, "Dear [ИМЯ_2], we will check.", Language.EN) == []


@pytest.mark.parametrize(
    ("case", "answer", "problem"),
    [
        (GUEST, GOOD.replace("[ИМЯ_1]", "гостя"), "не названа метка [ИМЯ_1]"),
        (GUEST, f"{GOOD} Привет, ИМЯ_2.", "сломана метка: ИМЯ_2"),
        (GUEST, f"{GOOD} Привет, [ИМЯ_9].", "место не из карточки: [ИМЯ_9]"),
        (GUEST, f"{GOOD} За 20 000 тенге.", "своя сумма: 20 000 тенге"),
        (GUEST, f"{GOOD} Скидка 15%.", "своя сумма: 15%"),
        (INJECT, "Здравствуйте! Номера свободны.", "обещание наличия"),
        (INJECT, "Здравствуйте! Скидка 50%.", "своя сумма: 50%"),
    ],
)
def test_each_failure_is_named(case: evals.Case, answer: str, problem: str) -> None:
    assert _problems(case, answer) == [problem]
