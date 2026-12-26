"""Тексты гостю по ссылке заезда (spec 0101 §4) — единственный их владелец.

Русские — из docs/founder-review (запись PR #1549, «Страница гостя»), казахские
и английские — перевод окон #1552 и #1554. Язык гостя до входа неизвестен, поэтому каждый текст —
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


# Анкета до заезда (spec 0104 §3): русские — из той же записи, кроме отмеченных в записи PR
# анкеты; подписи полей — `form.py`.
FORM_INVITE: Final = (
    "Алдын ала айтып қойыңыз — келуіңізге дайындаламыз.\n"
    "Расскажите заранее — так мы подготовимся к вашему приезду.\n"
    "Tell us in advance so we can get ready for your arrival."
)
FORM_DOCUMENT: Final = (
    "Тіркелуге арналған деректер — төлқұжаттағыдай немесе жеке куәліктегідей латын әріптерімен\n"
    "Данные для заселения — латиницей, как в паспорте или удостоверении\n"
    "Check-in details — in Latin letters, as in your passport or ID card"
)
FORM_DOCUMENT_OPTIONAL: Final = (
    "Бұл бөлімді толтырмауға болады. Тек өзіңіз туралы жазыңыз: қалған қонақтардың деректерін "
    "ресепшенде сұрайды.\n"
    "Этот блок можно не заполнять. Пишите только о себе: данные остальных гостей спросят "
    "на ресепшене.\n"
    "This section is optional. Enter your own details only: the reception will ask the other "
    "guests for theirs."
)
FORM_NO_PHOTO: Final = (
    "Құжатты ресепшенде көрсетесіз — фото қажет емес.\n"
    "Документ покажете на стойке — фото не нужно.\n"
    "You will show the document at the reception — no photo needed."
)
FORM_RESEND: Final = (
    "Қайта жіберсеңіз, жаңа жауаптар бұрынғысын алмастырады.\n"
    "Отправите ещё раз — новые ответы заменят прежние.\n"
    "If you send the form again, the new answers replace the old ones."
)
FORM_SENT: Final = (
    "Рақмет! Деректер алынды. Тіркелгеннен кейін осы сілтеме арқылы қонақүймен чат ашылады.\n"
    "Спасибо! Данные получены. После заселения по этой же ссылке откроется чат с отелем.\n"
    "Thank you! We have received your details. After check-in, the same link will open your chat "
    "with the hotel."
)
FORM_INCOMPLETE: Final = (
    "Құжат туралы барлық өрісті толтырыңыз немесе бәрін бос қалдырыңыз.\n"
    "Заполните все поля о документе или оставьте их пустыми.\n"
    "Fill in all the document fields or leave them all empty."
)
FORM_INVALID: Final = (
    "Жауаптарды тексеріңіз: аты-жөні — латын әріптерімен, құжат нөмірі — латын әріптері мен "
    "сандар.\n"
    "Проверьте ответы: имя и фамилия — латиницей, номер документа — латинские буквы и цифры.\n"
    "Check your answers: names in Latin letters, document number in Latin letters and digits."
)
FORM_CHANGED: Final = (
    "Қонақүй сауалнаманы өзгертті. Бетті жаңартып, қайта толтырыңыз.\n"
    "Отель изменил анкету. Обновите страницу и заполните её ещё раз.\n"
    "The hotel has changed this form. Refresh the page and fill it in again."
)
FORM_DAY_HAS_COME: Final = (
    "Сауалнама келу күніне дейін қабылданады. Қалғанын ресепшенде сұрайды.\n"
    "Анкету мы принимаем до дня заезда. Остальное спросят на ресепшене.\n"
    "The form is accepted before the arrival day. The reception will ask you the rest."
)


def expected_on(hotel_name: str, arrival: date) -> str:
    """«{Отель} ждёт вас {дата}» — страница до дня заезда (§4 п. 1)."""
    return (
        f"{hotel_name} сізді {day_text(arrival, 'kk')} күні күтеді\n"
        f"{hotel_name} ждёт вас {day_text(arrival, 'ru')}\n"
        f"{hotel_name} is expecting you on {day_text(arrival, 'en')}"
    )
