"""«Предложить ответ» в карточке запроса «Продаж» (spec 0098 §7, ADR-030, п. 6; #1517).

Раздел «Ответ клиенту»: сотрудник выбирает письмо и язык, модель пишет черновик по полям карточки
(`ai/sales/draft.py`), отправляет менеджер — из «Написать письмо» или скопировав текст (P-9).
Черновик не хранится: страница закрыта — его нет.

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
from hospitality.staff_portal import ai_consent
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.sales_views import is_open

LETTER_LABELS: Final = {
    Letter.REPLY: "Ответ",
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
}


def switched_on() -> bool:
    """Черновик есть на этом сервере: выключатель контура и модель назначения `sales`."""
    settings = get_settings()
    return settings.enable_sales_draft and bool(settings.llm_model_sales)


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
    return {
        "draft": {
            "texts": TEXTS,
            "messages": MESSAGES,
            "letters": [
                {"value": key.value, "label": label, "current": key is letter}
                for key, label in LETTER_LABELS.items()
            ],
            "languages": [
                {"value": key.value, "label": label, "current": key is language}
                for key, label in LANGUAGE_LABELS.items()
            ],
        }
    }
