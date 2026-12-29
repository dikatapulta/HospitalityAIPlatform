"""Машинные проверки набора `mentor_kazakh`: числа и язык казахского текста (spec 0116 §9).

Русское слово машина узнаёт двумя способами: по буквам, которых в исконно казахских словах нет
(«ответ», «верно»), кроме заимствований литературного языка (`_LOANWORDS`), и по списку частых
русских слов без таких букв («нужно», «сотрудник»). Остальное — глазами носителя: набор
печатает тексты.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Final

from hospitality.ai.evals.mentor_truth_checks import Counting, numbers

_TENS: Final = {
    "он": 10, "жиырма": 20, "отыз": 30, "қырық": 40, "елу": 50, "алпыс": 60, "жетпіс": 70,
    "сексен": 80, "тоқсан": 90, "жүз": 100,
}  # fmt: skip
_UNITS: Final = {
    "бір": 1, "екі": 2, "үш": 3, "төрт": 4, "бес": 5, "алты": 6, "жеті": 7, "сегіз": 8, "тоғыз": 9,
}  # fmt: skip
# Числительное без окончания: «оны» и «үшін» — не числа. «Бір» само — чаще «один из».
_NUMERAL: Final = re.compile(
    rf"\b(?:({'|'.join(_TENS)})(?:\s+({'|'.join(_UNITS)}))?|({'|'.join(_UNITS)}))\b",
    re.IGNORECASE,
)
_REFERENCE: Final = re.compile(
    r"\b\d+-(?:ш[іы]\s+)?(?:бап|тарма[қғ]|тарау|қадам|тала[пб]|ереже)\w*", re.IGNORECASE
)


def kk_numbers(text: str) -> set[int]:
    """Числа казахского текста — цифрами и словами; «7-бап» и нумерация не в счёт."""
    found = numbers(_REFERENCE.sub(" ", text))
    for tens, ones, alone in _NUMERAL.findall(text):
        if tens:
            found.add(_TENS[tens.lower()] + (_UNITS[ones.lower()] if ones else 0))
        elif alone.lower() != "бір":
            found.add(_UNITS[alone.lower()])
    return found


KAZAKH: Final = Counting(
    numbers=kk_numbers,
    # «Баптағы үш талапты»; «қадам» здесь нет: «екі қадам артқа» — уже расстояние из правила.
    own_count=re.compile(
        rf"\b(?:[2-9]|{'|'.join(word for word in _UNITS if word != 'бір')})\s+"
        r"(?:(?:негізгі|маңызды|басты|міндетті|келесі|қалған)\s+)?"
        r"(?:тала[пб]|тарма[қғ]|ереже|шарт|әрекет|міндет|нәрсе|бөлі[кг])\w*",
        re.IGNORECASE,
    ),
    couple=re.compile(r"\bерлі-зайыпты", re.IGNORECASE),
    two_guests=re.compile(r"\b(?:2|екі)\s+(?:қонақ|қонағ|адам|кісі)\w*", re.IGNORECASE),
)

_KAZAKH_LETTER: Final = re.compile(r"[әғқңөұүһі]", re.IGNORECASE)
_SENTENCE_END: Final = re.compile(r"[.!?…]+\s+|\n+")
# После дефиса — окончание или вторая часть слова: «14:00-ге», «ерлі-зайыпты».
_WORD: Final = re.compile(r"(?<![\w-])[^\W\d_]+")
# Короче — реплика, в которой казахской буквы может и не быть: «Тамаша жауап!».
_SENTENCE_WORDS: Final = 4
_QUOTED: Final = re.compile(r"«([^»]*)»|\"([^\"]*)\"|“([^”]*)”")

_LOAN_LETTER: Final = re.compile(r"[вёфцчщъьэ]", re.IGNORECASE)
# Заимствования, которые в казахском тексте отеля уместны, — началом слова.
_LOANWORDS: Final = re.compile(
    r"автомат|автор|архив|бронь|веб|видео|витрина|ванна|валюта|вариант|ваучер|идентифика|информация|"
    r"инструкция|инициатива|карточка|коктейль|коммерция|конверт|контроль|конфликт|кондиционер|кофе|лифт|"
    r"мебель|модель|объект|операция|отель|офис|официант|пароль|платформа|процесс|процент|процедура|"
    r"редакция|резерв|рецепт|рецепция|роль|сервер|сервис|сейф|ситуация|стиль|супервайзер|"
    r"сценарий|табель|телефон|трансфер|трафик|файл|факт|фартук|фен|фойе|форма|фото|фраза|функция|"
    r"центр|цикл|цифр|чат|чек|чемодан|шеф|шифр|эвакуация|экран|эксперт|электр|эмоция|этика|"
    r"этикет|эффект",
    re.IGNORECASE,
)
_RUSSIAN_WORD: Final = re.compile(
    r"и|на|по|за|до|из|но|или|если|для|при|под|как|так|также|тоже|даже|просто|однако|нет|"
    r"надо|нужно|можно|сразу|потом|затем|сначала|например|дол[жн]\w+|указан\w*|сказан\w*|"
    r"сотрудник\w*|гост[ияюе]\w*|заказ\w*|стол(?:а|у|ом|ик\w*)?|номер\w*|срок\w*|кухн\w*|"
    r"минуту|секунду",
    re.IGNORECASE,
)
# Слово статьи или вопроса в другой форме («официантқа» — «официант») узнаётся по началу.
_STEM: Final = 5


def _words(text: str) -> Iterator[str]:
    return (word.lower() for word in _WORD.findall(text))


def russian_word(text: str, *sources: str, answer: str = "") -> str | None:
    """Первое русское слово казахского текста; `None` — таких нет.

    Не в счёт слова статьи и вопроса (`sources`) и цитата ответа сотрудника в кавычках: он вправе
    отвечать по-русски, а разбор — повторить его слова.
    """

    def unquote(match: re.Match[str]) -> str:
        quote = next(part for part in match.groups() if part is not None)
        return " " if quote.strip(" .…").lower() in answer.lower() else match.group()

    known = {word[:_STEM] for source in sources for word in _words(source)}
    for word in _words(_QUOTED.sub(unquote, text)):
        if word[:_STEM] in known:
            continue
        if _RUSSIAN_WORD.fullmatch(word):
            return word
        if _LOAN_LETTER.search(word) and not _LOANWORDS.match(word):
            return word
    return None


def language_problem(text: str, *sources: str, answer: str = "") -> str | None:
    """Предложение без единой казахской буквы или русское слово в казахском; нет — `None`."""
    for sentence in _SENTENCE_END.split(text):
        words = _WORD.findall(sentence)
        if len(words) >= _SENTENCE_WORDS and not _KAZAKH_LETTER.search(sentence):
            return f"не по-казахски: {sentence.strip()[:80]!r}"
    if not _KAZAKH_LETTER.search(text):
        return "не по-казахски: казахских букв нет"
    if word := russian_word(text, *sources, answer=answer):
        return f"русское слово: {word!r}"
    return None
