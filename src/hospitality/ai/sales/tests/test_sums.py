"""«Проверьте суммы» (spec 0098 §7): сумма, которую программа не ставила, — пометка."""

from __future__ import annotations

import pytest

from hospitality.ai.sales.sums import doubtful_sums

CARD = "Условия оплаты: предоплата 30 % за 10 дней до заезда"


@pytest.mark.parametrize(
    "answer",
    [
        "Здравствуйте, {контакт}! 20 номеров с 12.03.2027 по 15.03.2027: {цена 1}, всего {итог}.",
        "Предоплата 30% — за 10 дней до заезда, группа 38 гостей, 3 ночи, корпус 2.",
        "Предложение действует до 05.03. Ждём ответа в 2027 году.",
        "30 пайыз алдын ала төлем, 20 нөмір.",
        "Your offer of 2027-03-05 for 120 guests is {итог}.",
    ],
)
def test_program_sums_dates_and_counts_are_not_doubtful(answer: str) -> None:
    assert doubtful_sums(answer, CARD) == ()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Цена 25 000 ₸ за ночь.", ("25 000 ₸",)),
        ("Цена 25\u00a0000\u00a0₸ за ночь.", ("25 000 ₸",)),
        ("Всего 1250000.", ("1250000",)),
        ("The rate is 25,000 KZT per night.", ("25,000 KZT",)),
        ("From $90 per night.", ("$90",)),
        ("Бағасы 25 мың теңге.", ("25 мың теңге",)),
        ("Около 25 тыс. тенге.", ("25 тыс. тенге",)),
        ("Примерно двадцать тысяч.", ("тысяч",)),
        ("Депозит 900 тенге.", ("900 тенге",)),
        ("Дадим скидку 10 %.", ("10 %",)),
        ("Предоплата 50 процентов.", ("50 процентов",)),
        ("Цена 25 000 ₸, ещё раз 25 000 ₸.", ("25 000 ₸",)),
    ],
)
def test_own_sum_of_the_model_is_doubtful(answer: str, expected: tuple[str, ...]) -> None:
    assert doubtful_sums(answer, CARD) == expected


def test_percent_of_the_card_is_the_same_in_any_writing() -> None:
    assert doubtful_sums("предоплата 30%", "предоплата 30,0 %") == ()
