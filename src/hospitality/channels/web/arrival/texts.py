"""Тексты гостю по ссылке заезда (spec 0101 §4) — единственный их владелец.

Русские — из docs/founder-review (запись PR #1549, «Страница гостя»), казахские
и английские — перевод окна #1552. Язык гостя до входа неизвестен, поэтому каждый текст —
тремя строками в порядке канона согласия: kk, ru, en (`tests/test_guest_static_texts.py`).
"""

from __future__ import annotations

from datetime import date
from typing import Final

from hospitality.channels.web.table.texts import day_text

WELCOME: Final = (
    "Қош келдіңіз! Бөлмеңіздің нөмірін енгізіңіз.\n"
    "Добро пожаловать! Введите номер вашей комнаты.\n"
    "Welcome! Enter your room number."
)
CHAT_AFTER_CHECK_IN: Final = (
    "Тіркелгеннен кейін осы жерде қонақүймен чат ашылады.\n"
    "После заселения здесь откроется чат с отелем.\n"
    "After check-in, your chat with the hotel will open here."
)
NOT_IN_HOUSE: Final = (
    "Чат тіркелгеннен кейін бірнеше минуттан соң ашылады. Ашылмаса — ресепшеннен QR-коды бар "
    "парақты сұраңыз.\n"
    "Чат откроется через несколько минут после заселения. Не открылся — попросите листок с QR "
    "на ресепшене.\n"
    "The chat opens a few minutes after check-in. If it doesn't, ask the reception for a sheet "
    "with a QR code."
)
WRONG_ROOM: Final = (
    "Нөмір сәйкес келмеді. Кілт-картадан тексеріңіз.\n"
    "Номер не совпал. Проверьте на карте-ключе.\n"
    "The room number didn't match. Check it on your key card."
)
LOCKED: Final = (
    "Сілтеме бұғатталды. Ресепшеннен QR-коды бар парақты сұраңыз.\n"
    "Ссылка заблокирована. Попросите листок с QR на ресепшене.\n"
    "This link is locked. Ask the reception for a sheet with a QR code."
)
EXPIRED: Final = (
    "Сілтеме енді жарамсыз. Ресепшеннен QR-коды бар парақты сұраңыз.\n"
    "Ссылка больше не действует. Попросите листок с QR на ресепшене.\n"
    "This link is no longer valid. Ask the reception for a sheet with a QR code."
)


def expected_on(hotel_name: str, arrival: date) -> str:
    """«{Отель} ждёт вас {дата}» — страница до дня заезда (§4 п. 1)."""
    return (
        f"{hotel_name} сізді {day_text(arrival, 'kk')} күні күтеді\n"
        f"{hotel_name} ждёт вас {day_text(arrival, 'ru')}\n"
        f"{hotel_name} is expecting you on {day_text(arrival, 'en')}"
    )
