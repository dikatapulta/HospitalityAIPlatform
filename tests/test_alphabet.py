"""Алфавит текста — `shared/alphabet.py` (#1043, spec 0035 §8.2, spec 0089, #1284)."""

from __future__ import annotations

import pytest

from hospitality.shared.alphabet import (
    Alphabet,
    alphabet_share,
    dominant_alphabet,
    has_cyrillic,
    letter_alphabet,
    word_majority,
)


@pytest.mark.parametrize(
    ("char", "expected"),
    [
        ("a", Alphabet.LATIN),
        ("ş", Alphabet.LATIN),  # турецкий
        ("я", Alphabet.CYRILLIC),
        ("ё", Alphabet.CYRILLIC),
        ("ә", Alphabet.CYRILLIC),  # казахский
        ("Қ", Alphabet.CYRILLIC),
        ("早", Alphabet.OTHER),
        ("न", Alphabet.OTHER),  # хинди
        ("7", None),
        ("?", None),
        ("🙂", None),
    ],
)
def test_letter_alphabet(char: str, expected: Alphabet | None) -> None:
    assert letter_alphabet(char) is expected


def test_has_cyrillic_sees_letters_outside_the_basic_range() -> None:
    # Прежняя проверка наборов `"а" <= c <= "я"` пропускала «ё» и казахские буквы.
    assert has_cyrillic("Hello, ёж")
    assert has_cyrillic("Сәлем")
    assert has_cyrillic("Ә")
    assert not has_cyrillic("Hello, world! 305 ✓")


def test_dominant_alphabet_needs_letters_and_a_clear_majority() -> None:
    assert dominant_alphabet("Hello there", min_letters=10, min_share=0.8) is Alphabet.LATIN
    assert dominant_alphabet("Hello", min_letters=10, min_share=0.8) is None
    # 8 латинских из 10 — ровно доля 0.8.
    assert dominant_alphabet("abcdefghЖЖ", min_letters=10, min_share=0.8) is Alphabet.LATIN
    assert dominant_alphabet("abcdefgЖЖЖ", min_letters=10, min_share=0.8) is None


def test_alphabet_share_counts_letters_only() -> None:
    assert alphabet_share("abcdЖ 305 ✓", Alphabet.LATIN) == 0.8
    assert alphabet_share("abcdЖ", Alphabet.CYRILLIC) == 0.2
    assert alphabet_share("Hello", Alphabet.OTHER) == 0.0
    # Без букв — доли нет, а не ноль: «305 ✅» не написан никаким алфавитом.
    assert alphabet_share("305 ✅", Alphabet.LATIN) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Живые прогоны 03.12 (#1284): по буквам латиницы 43–75 %, по словам — большинство.
        ("What time is завтрак?", Alphabet.LATIN),
        ("How much is a поздний выезд?", Alphabet.LATIN),
        ("The кондиционер is not working in my room.", Alphabet.LATIN),
        ("Где пароль от wifi?", Alphabet.CYRILLIC),
        # Дефис слово не рвёт: «check-out» — одно слово, иначе было бы 2 на 2.
        ("Можно поздний check-out?", Alphabet.CYRILLIC),
        ("What's the Wi-Fi пароль?", Alphabet.LATIN),
        # Поровну — большинства нет.
        ("Wi-Fi или breakfast завтрак", None),
        # Меньше 10 букв — алфавит не решён, как у dominant_alphabet.
        ("Is завтрак?", None),
        ("305 ✅", None),
    ],
)
def test_word_majority(text: str, expected: Alphabet | None) -> None:
    assert word_majority(text, min_letters=10) is expected


# Ссылка карты справочника города (spec 0085): 53 латинские буквы.
_MAP_URL = "https://www.google.com/maps/search/?api=1&query=Medeu+ice+rink+Almaty"


def test_link_letters_do_not_count() -> None:
    """Ревью PR #1086: буквы ссылки делали русский ответ «латиницей».

    Счётчик языка ответа записывал русскому гостю несовпадение («⚠️» в сводке), а
    рубеж перевода не переписывал русский ответ англичанину — латиницы со ссылкой
    больше 80 %.
    """
    reply = f"Вот карта катка: {_MAP_URL}"
    assert dominant_alphabet(reply, min_letters=10, min_share=0.8) is Alphabet.CYRILLIC
    assert alphabet_share(reply, Alphabet.LATIN) == 0.0
    assert word_majority(f"Каток здесь {_MAP_URL}", min_letters=10) is Alphabet.CYRILLIC
    # Ссылка в кавычках или скобках и `www.` без схемы — тоже ссылка.
    assert alphabet_share("Карта катка: «www.google.com/maps»", Alphabet.LATIN) == 0.0
    # Слова вокруг ссылки на месте: английский ответ остаётся латиницей.
    english = f"Here is the map: {_MAP_URL}"
    assert dominant_alphabet(english, min_letters=10, min_share=0.8) is Alphabet.LATIN
    # Только ссылка — букв нет, алфавит не решён.
    assert alphabet_share(_MAP_URL, Alphabet.LATIN) is None
