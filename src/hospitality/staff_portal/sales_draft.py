"""«Предложить ответ» в карточке запроса «Продаж» (spec 0098 §7, ADR-030, п. 6; #1517).

Раздел «Ответ клиенту»: сотрудник выбирает письмо и язык, модель пишет черновик по полям карточки
(`ai/sales/draft.py`), отправляет менеджер — из «Написать письмо» или скопировав текст (P-9).
Черновик не хранится: страница закрыта — его нет.

«Ответ на письмо клиента» (spec 0100 §10, #1530) — вариант того же списка: модель получает ещё и
последнее письмо клиента, обезличенное. Есть, когда включён свой выключатель
`ENABLE_SALES_DRAFT_FROM_LETTER`, на контуре подключён обезличиватель и письмо в ленте лежит; сам
по умолчанию не выбирается — отдать письмо ИИ решает менеджер.

Кнопка есть, когда сошлось всё: выключатель контура `ENABLE_SALES_DRAFT` и модель `LLM_MODEL_SALES`
(иначе действие — 404), сотрудник ведёт отдел запроса, запрос открыт и не обезличен, у
сотрудника отметка согласия на Anthropic (`AiSection.SALES_DRAFT`, spec 0082). Действие —
`sales_draft_api.py`. Надписи — запись founder-review 16.12 (PR #1501) и запись PR этой задачи.
"""

from __future__ import annotations

from typing import Any, Final

from hospitality.ai.sales import draft as sales_drafts
from hospitality.ai.sales.draft import Language, Letter
from hospitality.modules.sales import api as sales_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.ports.text_anonymizer import text_anonymizer_or_none
from hospitality.staff_portal import ai_consent
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.sales_views import is_open

LETTER_LABELS: Final = {
    Letter.REPLY: "Ответ",
    Letter.CLIENT_LETTER: "Ответ на письмо клиента",
    Letter.REMINDER: "Напоминание",
    Letter.FIRST: "Первое письмо",
}
LANGUAGE_LABELS: Final = {
    Language.RU: "Русский",
    Language.KK: "Қазақша",
    Language.EN: "English",
}
# Почему в черновике нет цен — менеджеру; клиенту причину не пишут.
PRICE_NOTES: Final = {
    sales_api.DraftPrice.MISSING: "Цен в черновике нет: расчёт не готов.",
    sales_api.DraftPrice.UNAPPROVED: "Цен в черновике нет: версию ещё не утвердили.",
    sales_api.DraftPrice.UNCHECKED: "Цен в черновике нет: не отмечено «Проверено в PMS».",
    sales_api.DraftPrice.EXPIRED: "Цен в черновике нет: срок предложения прошёл.",
}
TEXTS: Final = {
    "title": "Ответ клиенту",
    "hint": (
        "ИИ составит письмо по карточке запроса: даты, номера, расчёт, условия. Имена, названия "
        "и суммы в ИИ (Anthropic, США) не уходят — их подставляет программа."
    ),
    "from_letter": (
        "«Ответ на письмо клиента»: ИИ прочитает и последнее письмо клиента. Имена, названия, "
        "почту и телефоны в нём программа заменит метками вроде [ИМЯ_1], а даты, суммы и число "
        "гостей останутся. Вложения в ИИ не уходят."
    ),
    "letter": "Что написать",
    "language": "Язык письма",
    "button": "Предложить ответ",
    "busy": "Составляю черновик…",
    "result": "Черновик · предложил ИИ, отправляет менеджер",
    "shorter": "Короче",
    "longer": "Подробнее",
    "insert": "Вставить в письмо",
    # Не "copy": в шаблоне `t.copy` — метод словаря, а не надпись.
    "copy_button": "Скопировать",
    "seen": "Что видела модель",
}
# Ответы действия — показывает static/sales_draft.js.
MESSAGES: Final = {
    "failed": "Черновик сейчас не получить.",
    "sums": "Проверьте суммы: {sums}. В расчёте их нет.",
    "unfilled": "Впишите сами: {places}.",
    "replace": "В письме уже есть текст. Заменить его черновиком?",
    "edited": "Вы правили черновик. Заменить его новым?",
    "copied": "Скопировано.",
    "not_copied": "Не скопировалось — выделите текст и скопируйте сами.",
    "session": "Сессия истекла — войдите заново.",
    "consent": "Нет отметки о вашем согласии на передачу данных в Anthropic — её ставит менеджер.",
    "changed": "Пока вы смотрели, запрос изменился — обновите страницу.",
    "not_anonymized": (
        "Письмо клиента не удалось обезличить, в ИИ ничего не ушло. Выберите «Ответ» — он "
        "пишется по карточке."
    ),
}
LETTER_CUT_NOTE: Final = "Письмо клиента длинное: ИИ видел только его начало."


def switched_on() -> bool:
    """Черновик есть на этом сервере: выключатель контура и модель назначения `sales`."""
    settings = get_settings()
    return settings.enable_sales_draft and bool(settings.llm_model_sales)


def from_letter_on() -> bool:
    """«Ответ на письмо клиента» на этом сервере есть: свой выключатель и обезличиватель,
    которому на этом контуре можно отдавать письма (`build_text_anonymizer`)."""
    return (
        switched_on()
        and get_settings().enable_sales_draft_from_letter
        and text_anonymizer_or_none() is not None
    )


async def draft_context(
    staff: StaffContext, actor: sales_api.SalesActor, inquiry: sales_api.InquiryRead
) -> dict[str, Any]:
    """Раздел «Ответ клиенту»; кнопки этому сотруднику нет — раздела нет."""
    shown = (
        switched_on()
        and inquiry.editable
        and is_open(inquiry)
        and inquiry.anonymized_at is None
        and ai_consent.has(staff, AiSection.SALES_DRAFT)
    )
    if not shown:
        return {"draft": None}
    card = await sales_api.get_draft_card(actor, inquiry.id)
    letter, language = sales_drafts.suggest_letter(card), sales_drafts.suggest_language(card)
    from_letter = from_letter_on() and await sales_api.has_client_letter(actor, inquiry.id)
    return {
        "draft": {
            "texts": TEXTS,
            "messages": MESSAGES,
            "from_letter": from_letter,
            "letters": [
                {"value": key.value, "label": label, "current": key is letter}
                for key, label in LETTER_LABELS.items()
                if from_letter or key is not Letter.CLIENT_LETTER
            ],
            "languages": [
                {"value": key.value, "label": label, "current": key is language}
                for key, label in LANGUAGE_LABELS.items()
            ],
        }
    }
