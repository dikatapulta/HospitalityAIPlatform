"""Тексты гостю формы жалобы (spec 0119 §8) — единственный их владелец.

Язык страницы — телефона или выбранный в шапке, поэтому текст — по языку, а не тремя строками;
тремя строками — то, что гость видит вне формы: ссылка на экране кода и «здесь не работает».
`{phone}` — `TenantConfig.reception_phone`; отель его не задал — вариант `*_NO_PHONE`.
Казахский — перевод окон #1934 и #1940.
"""

from __future__ import annotations

from typing import Final

from hospitality.channels.common.consent import CONSENT_LANGUAGES

Localized = dict[str, str]

SUBTITLE: Final[Localized] = {"kk": "Шағым", "ru": "Жалоба", "en": "Complaint"}
START: Final[Localized] = {
    "kk": "Не болды? Бот емес, адам жауап береді. Шұғыл көмек керек болса, ресепшенге қоңырау "
    "шалыңыз: {phone}.",
    "ru": "Что случилось? Ответит человек, а не бот. Нужна срочная помощь — звоните на "
    "ресепшен: {phone}.",
    "en": "What happened? A person will reply, not a bot. If you need urgent help, call "
    "reception: {phone}.",
}
START_NO_PHONE: Final[Localized] = {
    "kk": "Не болды? Бот емес, адам жауап береді. Шұғыл көмек керек болса, ресепшенге "
    "хабарласыңыз.",
    "ru": "Что случилось? Ответит человек, а не бот. Нужна срочная помощь — обратитесь на "
    "ресепшен.",
    "en": "What happened? A person will reply, not a bot. If you need urgent help, contact "
    "reception.",
}
WHERE: Final[Localized] = {
    "kk": "Бұл қай жерде болды?",
    "ru": "Где это было?",
    "en": "Where was it?",
}
ROOM: Final[Localized] = {"kk": "{room}-бөлме", "ru": "Номер {room}", "en": "Room {room}"}
OTHER_PLACE: Final[Localized] = {
    "kk": "Басқа жерде",
    "ru": "В другом месте",
    "en": "Somewhere else",
}
CONTACT: Final[Localized] = {
    "kk": "Сізбен қалай хабарласамыз? Телефон, пошта немесе бөлме нөмірі. Өткізіп жіберуге "
    "болады, бірақ онда жауап бере алмаймыз.",
    "ru": "Как с вами связаться? Телефон, почта или номер комнаты. Можно пропустить, но тогда "
    "мы не сможем ответить.",
    "en": "How can we reach you? Phone, email or room number. You can skip this, but then we "
    "can't reply.",
}
PHOTOS: Final[Localized] = {
    "kk": "Үш фотоға дейін тіркеуге болады.",
    "ru": "Можно приложить до трёх фото.",
    "en": "You can add up to three photos.",
}
ADD_PHOTO: Final[Localized] = {"kk": "Фото қосу", "ru": "Добавить фото", "en": "Add a photo"}
REMOVE_PHOTO: Final[Localized] = {
    "kk": "Фотоны алып тастау",
    "ru": "Убрать фото",
    "en": "Remove photo",
}
SEND: Final[Localized] = {"kk": "Жіберу", "ru": "Отправить", "en": "Send"}
EMPTY: Final[Localized] = {
    "kk": "Не болғанын жазыңыз.",
    "ru": "Напишите, что случилось.",
    "en": "Please write what happened.",
}
ACCEPTED: Final[Localized] = {
    "kk": "Рахмет. №{number} шағым жауапты қызметкерге берілді.",
    "ru": "Спасибо. Жалоба №{number} передана ответственному сотруднику.",
    "en": "Thank you. Complaint No. {number} has been passed to the person responsible.",
}
FAILED: Final[Localized] = {
    "kk": "Қазір жіберу мүмкін болмады. Ресепшенге айтыңыз немесе қоңырау шалыңыз: {phone}.",
    "ru": "Сейчас отправить не получилось. Скажите на ресепшене или позвоните: {phone}.",
    "en": "We couldn't send this right now. Please tell reception or call: {phone}.",
}
FAILED_NO_PHONE: Final[Localized] = {
    "kk": "Қазір жіберу мүмкін болмады. Ресепшенге айтыңыз.",
    "ru": "Сейчас отправить не получилось. Скажите на ресепшене.",
    "en": "We couldn't send this right now. Please tell reception.",
}

# Лист QR, висящий на месте (`staff_portal/complaint_sheets.py`).
SHEET_TITLE: Final[Localized] = {
    "kk": "Бірдеңе ұнамады ма? Бізге айтыңыз",
    "ru": "Что-то не так? Расскажите нам",
    "en": "Something wrong? Tell us",
}
SHEET_HINT: Final[Localized] = {
    "kk": "QR-кодты сканерлеңіз — бот емес, адам жауап береді",
    "ru": "Отсканируйте QR-код — ответит человек, а не бот",
    "en": "Scan the QR code — a person will reply, not a bot",
}

# Экран ввода кода чата: язык гостя до входа неизвестен.
WITHOUT_CODE: Final = (
    "Шағымды кодсыз да жазуға болады\n"
    "Пожаловаться можно и без кода\n"
    "You can send a complaint without the code"
)
_CLOSED: Final[Localized] = {
    "kk": "Шағым нысаны бұл жерде жұмыс істемейді. Ресепшенге айтыңыз немесе қоңырау "
    "шалыңыз: {phone}.",
    "ru": "Форма жалоб здесь не работает. Скажите на ресепшене или позвоните: {phone}.",
    "en": "The complaint form isn't available here. Please tell reception or call: {phone}.",
}
_CLOSED_NO_PHONE: Final[Localized] = {
    "kk": "Шағым нысаны бұл жерде жұмыс істемейді. Ресепшенге айтыңыз.",
    "ru": "Форма жалоб здесь не работает. Скажите на ресепшене.",
    "en": "The complaint form isn't available here. Please tell reception.",
}


def closed(phone: str | None) -> str:
    """Форму выключили, а QR ещё висит, — куда идти, на трёх языках."""
    texts = _CLOSED if phone else _CLOSED_NO_PHONE
    return "\n".join(texts[code].replace("{phone}", phone or "") for code in CONSENT_LANGUAGES)
