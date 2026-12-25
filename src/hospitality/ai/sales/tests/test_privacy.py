"""Что из слов менеджера не уходит модели (ADR-030, п. 6): контакты, названия, имена."""

from __future__ import annotations

import pytest

from hospitality.ai.sales.privacy import is_private

PRIVATE = ("ТОО «Ромашка Трэвел»", "Иванов Пётр Сергеевич", "ivanov@client.test")


@pytest.mark.parametrize(
    "text",
    [
        "Предоплата 30 % за 10 дней до заезда. Остаток — при заезде.",
        "завтрак, парковка и ранний заезд с 10:00",
        "Кофе-брейк на двоих",
        "Штраф 1 250 000 тенге при отмене за 3 дня",
        "Завтрак входит\nУжин — отдельно",
        "Breakfast included. Late check-out on request.",
        "",
    ],
)
def test_ordinary_terms_go_to_the_model(text: str) -> None:
    assert not is_private(text, PRIVATE)


@pytest.mark.parametrize(
    "text",
    [
        "оплачивает Ромашка по счёту",
        "согласовано с ивановым",  # имя карточки — в любом падеже и регистре
        "Свадьба Айгерим и Дамира",  # имени в карточке нет — слово с большой буквы
        "скидку обещал Ахметов",
        "счёт на ТОО по договору",
        "аренда зала «Алатау»",
        "звонить 8 701 123 45 67",
        "БИН 123456789012",
        "счёт KZ86125KZT5004100100",
        "подтвердить на sales@client.test",
        "условия на https://client.test/terms",
    ],
)
def test_names_and_contacts_stay_here(text: str) -> None:
    assert is_private(text, PRIVATE)


def test_room_type_is_checked_without_capital_letters() -> None:
    """Тип номера пишется с больших букв и именем от этого не становится."""
    assert not is_private("Deluxe King", PRIVATE, proper_names=False)
    assert not is_private("Стандарт Двухместный", PRIVATE, proper_names=False)
    assert is_private("Люкс для Иванова", PRIVATE, proper_names=False)
    assert is_private("Люкс (87011234567)", PRIVATE, proper_names=False)


def test_common_words_of_a_company_name_are_not_the_client() -> None:
    assert not is_private("сервис в номер", ("Группа компаний Сервис",))
