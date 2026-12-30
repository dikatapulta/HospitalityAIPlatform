"""Вопрос гостю после итога жалобы: тексты, кнопки и ответ (spec 0119 §5, §8; issue #1939).

Дело закрыли — гостя спрашивают в его диалоге: «Мы занимались вашей жалобой №14. Сейчас всё
хорошо?» с двумя кнопками. Общее для каналов — здесь; отправляет подписчик
`channels/telegram/complaint_question.py`, кнопки веб-чата рисует его страница
(`channels/web/feedback`), нажатие в Telegram приходит `CALLBACK`'ом. В WhatsApp вопрос не
уходит — ответ гостя вносит ответственный, как за форму по QR.

Модели на пути нет: тексты статические, на языке жалобы. Язык неизвестен — три подряд (канон
приветствия, `consent.languages_for`), не из трёх — английский.
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.channels.common.guest_turn import reception_reply
from hospitality.modules.feedback import api as feedback_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

Answer = feedback_api.ComplaintAnswer

_LANGUAGES: Final = ("kk", "ru", "en")
_QUESTION: Final[dict[str, str]] = {
    "kk": "№{number} шағымыңызбен айналыстық. Қазір бәрі жақсы ма?",
    "ru": "Мы занимались вашей жалобой №{number}. Сейчас всё хорошо?",
    "en": "We've been working on your complaint No. {number}. Is everything all right now?",
}
BUTTONS: Final[dict[feedback_api.ComplaintAnswer, dict[str, str]]] = {
    Answer.RESOLVED: {"kk": "Иә, бәрі жақсы", "ru": "Да, всё хорошо", "en": "Yes, all good"},
    Answer.NOT_RESOLVED: {
        "kk": "Жоқ, шешілмеді",
        "ru": "Нет, не решено",
        "en": "No, not resolved",
    },
}
_BUTTONS_ANY_LANGUAGE: Final = {
    Answer.RESOLVED: "Иә · Да · Yes",
    Answer.NOT_RESOLVED: "Жоқ · Нет · No",
}
_THANKS: Final[dict[feedback_api.ComplaintAnswer, dict[str, str]]] = {
    Answer.RESOLVED: {
        "kk": "Айтқаныңызға рахмет.",
        "ru": "Спасибо, что сказали.",
        "en": "Thank you for telling us.",
    },
    Answer.NOT_RESOLVED: {
        "kk": "Мәселе шешілмегенін жауапты қызметкерге жеткіздік.",
        "ru": "Передали ответственному, что вопрос не решён.",
        "en": "We've told the person responsible that it isn't resolved.",
    },
}
# Кнопка нажата второй раз, дело уже снова открыто или проживание другое.
_NOT_APPLICABLE: Final[dict[str, str]] = {
    "kk": "Бұл сұраққа жауап бұрын алынған. Көмек керек болса, жазыңыз.",
    "ru": "Ответ на этот вопрос уже получен. Если нужна помощь, напишите.",
    "en": "We already have an answer to this question. If you need help, just write.",
}

# Данные кнопки Telegram: "cmp:<uuid>:yes" — 44 байта при лимите Telegram в 64.
_CALLBACK_PREFIX: Final = "cmp"
_CODES: Final = {"yes": Answer.RESOLVED, "no": Answer.NOT_RESOLVED}


def question_key(card_request_id: uuid.UUID) -> str:
    """Ключ вопроса (P-8): у каждого закрытия дела своя карточка — и свой вопрос."""
    return f"guest:complaint_question:{card_request_id}"


def question_text(number: int, language: str | None) -> str:
    return _localized(_QUESTION, language).replace("{number}", str(number))


def thanks_text(answer: feedback_api.ComplaintAnswer, language: str | None) -> str:
    return _localized(_THANKS[answer], language)


def answer_buttons(complaint_id: uuid.UUID, language: str | None) -> list[tuple[str, str]]:
    """Кнопки Telegram: данные нажатия и надпись."""
    return [
        (
            f"{_CALLBACK_PREFIX}:{complaint_id}:{code}",
            _BUTTONS_ANY_LANGUAGE[answer]
            if language is None
            else BUTTONS[answer][_known(language)],
        )
        for code, answer in _CODES.items()
    ]


async def answer_from_button(
    data: str | None, *, stay_id: uuid.UUID | None, language: str | None
) -> str | None:
    """Нажатая кнопка Telegram → записанный ответ и текст гостю; None — кнопка не отсюда.

    `stay_id` — живая привязка чата: чужое дело домен по нему не отдаст. Гость уже выехал
    (привязки нет) — ответа нет, как и у повторного нажатия.
    """
    parsed = _parse(data)
    if parsed is None:
        return None
    complaint_id, answer = parsed
    if stay_id is None:
        return _localized(_NOT_APPLICABLE, language)
    try:
        case = await feedback_api.record_guest_answer(complaint_id, answer, stay_id=stay_id)
    except AppError as error:
        logger.info(
            "complaint_answer_rejected", complaint_id=str(complaint_id), error_code=error.code
        )
        if error.code in (
            feedback_api.ERR_COMPLAINT_CARD_FAILED,
            feedback_api.ERR_FEEDBACK_BUSY,
        ):
            # Людей не позвали, а при «занято» и ответ не записан: «передали» было бы неправдой.
            return await reception_reply()
        if error.code in (
            feedback_api.ERR_COMPLAINT_NOT_FOUND,
            feedback_api.ERR_COMPLAINT_NOT_APPLICABLE,
        ):
            return _localized(_NOT_APPLICABLE, language)
        raise
    return thanks_text(answer, case.language)


def _parse(data: str | None) -> tuple[uuid.UUID, feedback_api.ComplaintAnswer] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != _CALLBACK_PREFIX or parts[2] not in _CODES:
        return None
    try:
        return uuid.UUID(parts[1]), _CODES[parts[2]]
    except ValueError:
        return None


def _known(language: str) -> str:
    return language if language in _LANGUAGES else "en"


def _localized(texts: dict[str, str], language: str | None) -> str:
    if language is None:
        return "\n".join(texts[key] for key in _LANGUAGES)
    return texts[_known(language)]
