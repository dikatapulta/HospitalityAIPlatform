"""Текст письма до заезда — единственный владелец (spec 0101 §6).

Два варианта: с анкетой (`prearrival.form_enabled`) и без неё — письмо без анкеты её не
обещает. Русский текст показан основателю 16.12.2026 (запись founder-review PR #1549). Имени
гостя, номера брони и комнаты в письме нет: письмо могло уйти не тому человеку. Язык строки
отчёта — kk, ru или en — даёт письмо на нём одном, любой другой и пустой — на всех трёх.
Последней строкой — адрес отказа от писем: одношаговую отписку показывает не всякая почта.
"""

from __future__ import annotations

from datetime import date
from typing import Final

LANGUAGES: Final = ("kk", "ru", "en")

# Даты словами: казахский — «26 желтоқсанда» (местный падеж), русский — родительный.
_MONTHS: Final[dict[str, tuple[str, ...]]] = {
    "kk": (
        "қаңтарда",
        "ақпанда",
        "наурызда",
        "сәуірде",
        "мамырда",
        "маусымда",
        "шілдеде",
        "тамызда",
        "қыркүйекте",
        "қазанда",
        "қарашада",
        "желтоқсанда",
    ),
    "ru": (
        "января",
        "февраля",
        "марта",
        "апреля",
        "мая",
        "июня",
        "июля",
        "августа",
        "сентября",
        "октября",
        "ноября",
        "декабря",
    ),
    "en": (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ),
}

_GREETING: Final = {
    "kk": "сізді {day} күтеміз",
    "ru": "ждём вас {day}",
    "en": "we look forward to seeing you on {day}",
}
_PLAIN: Final = {
    "kk": "Тіркелгеннен кейін осы сілтеме қонақүй чатын ашады — бөлме нөмірін енгізіңіз, "
    "код қажет емес.",
    "ru": "После заселения эта ссылка откроет чат с отелем — введите номер комнаты, код не "
    "понадобится.",
    "en": "After check-in this link opens the chat with the hotel — enter your room number, no "
    "code needed.",
}
_WITH_FORM: Final = {
    "kk": "Сілтеме арқылы келу уақытын және тілектеріңізді алдын ала хабарлауға болады. "
    "Тіркелгеннен кейін сол сілтеме қонақүй чатын ашады — бөлме нөмірін енгізіңіз.",
    "ru": "По ссылке можно заранее сообщить время приезда и пожелания. После заселения та же "
    "ссылка откроет чат с отелем — введите номер комнаты.",
    "en": "Use the link to tell us your arrival time and wishes in advance. After check-in the "
    "same link opens the chat with the hotel — enter your room number.",
}
_ONLY_LETTER: Final = {
    "kk": "Бұл — брондауыңыз бойынша жалғыз хат. Брондамаған болсаңыз, сілтемені ашпаңыз.",
    "ru": "Это единственное письмо по вашей брони. Не бронировали — просто не открывайте ссылку.",
    "en": "This is the only e-mail about your booking. If you did not book, simply do not open "
    "the link.",
}
_STOP: Final = {
    "kk": "Мұндай хаттарды жібермеу",
    "ru": "Не присылать такие письма",
    "en": "Stop these letters",
}


def render_letter(
    *,
    hotel_name: str,
    arrival: date,
    url: str,
    optout_url: str,
    lang: str | None,
    with_form: bool,
) -> tuple[str, str]:
    """Тема и текст письма; ссылка — отдельной строкой у каждого языка, отказ — в конце."""
    hotel = " ".join(hotel_name.split()) or "Hotel"
    languages = (lang,) if lang in LANGUAGES else LANGUAGES
    greetings = {
        code: _GREETING[code].format(day=f"{arrival.day} {_MONTHS[code][arrival.month - 1]}")
        for code in languages
    }
    subject = f"{hotel}: " + " · ".join(greetings.values())
    body = _WITH_FORM if with_form else _PLAIN
    parts = [
        f"{hotel}: {greetings[code]}. {body[code]}\n\n{url}\n\n{_ONLY_LETTER[code]}"
        for code in languages
    ]
    stop = " · ".join(_STOP[code] for code in languages)
    return subject, "\n\n———\n\n".join(parts) + f"\n\n{stop}: {optout_url}\n"
