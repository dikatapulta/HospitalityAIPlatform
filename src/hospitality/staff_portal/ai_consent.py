"""Отметка согласия сотрудника на ИИ-раздел в кабинете (spec 0082 §2.3, issue #985).

Раздел знает своего получателя (`SECTION_RECIPIENTS` — пункты 2–6 и 8 бланка согласия), а
проверка одна — `require` в `require_section` раздела: через неё идут его страницы и
JSON-действия, а меню и главная спрашивают `has`. Отметку ставит менеджер в «Сотрудниках»
(`team.py`, `team_api.py`); суперадмину она не нужна (`StaffContext.has_ai_consent`).
Тексты — spec 0082 §3, запись founder-review PR #1003.
"""

from __future__ import annotations

import enum
from typing import Final

from hospitality.platform.config import TenantConfig
from hospitality.platform.models import AiRecipient
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


class AiSection(enum.StrEnum):
    """ИИ-раздел кабинета, который отдаёт тексты сотрудника получателю в США."""

    MENTOR = "mentor"
    IDEAS = "ideas"
    # Кнопка «Оформить» в служебной записке (spec 0077 §7, PR 6).
    MEMO_FORMAT = "memo_format"
    # «Предложить ответ» в карточке запроса «Продаж» (spec 0098 §7): свой пункт 6 бланка.
    SALES_DRAFT = "sales_draft"
    # «Помощник» кабинета (spec 0094 §6): свой пункт 4 бланка, отдельно от пункта 3.
    STAFF_HELP = "staff_help"
    # Голос в «Тренировке» и «Кодексе» «Наставника» (spec 0110 §8): пункт 5 бланка. Раздел
    # «Наставник» открывает `MENTOR`, эта отметка — только кнопки голоса в нём.
    MENTOR_VOICE = "mentor_voice"
    # «Ответы на отзывы» (spec 0111 §4): свой пункт 8 бланка.
    REVIEWS = "reviews"


SECTION_RECIPIENTS: Final[dict[AiSection, AiRecipient]] = {
    AiSection.MENTOR: AiRecipient.OPENAI,
    AiSection.IDEAS: AiRecipient.ANTHROPIC,
    AiSection.MEMO_FORMAT: AiRecipient.ANTHROPIC,
    AiSection.SALES_DRAFT: AiRecipient.ANTHROPIC_SALES,
    AiSection.STAFF_HELP: AiRecipient.ANTHROPIC_HELP,
    AiSection.MENTOR_VOICE: AiRecipient.VOICE,
    AiSection.REVIEWS: AiRecipient.ANTHROPIC_REVIEWS,
}

# Тексты (spec 0082 §3; показаны основателю 11.11 файлом диспетчеру).
SECTION_TITLES: Final[dict[AiSection, str]] = {
    AiSection.MENTOR: "«Наставник»",
    AiSection.IDEAS: "«Предложить идею»",
    AiSection.MEMO_FORMAT: "«Оформить»",
    AiSection.SALES_DRAFT: "«Предложить ответ»",
    AiSection.STAFF_HELP: "«Помощник»",
    AiSection.MENTOR_VOICE: "Голос в «Наставнике»",
    AiSection.REVIEWS: "«Ответы на отзывы»",
}
RECIPIENT_NAMES: Final[dict[AiRecipient, str]] = {
    AiRecipient.OPENAI: "OpenAI (США)",
    AiRecipient.ANTHROPIC: "Anthropic (США)",
    AiRecipient.ANTHROPIC_SALES: "Anthropic (США)",
    AiRecipient.ANTHROPIC_HELP: "Anthropic (США)",
    # Речь распознаёт сервер отеля; за границу звук идёт только транзитом (spec 0110 §8).
    AiRecipient.VOICE: "Cloudflare (США)",
    AiRecipient.ANTHROPIC_REVIEWS: "Anthropic (США)",
}
# Галочки строки «Сотрудников» — по пункту бланка.
RECIPIENT_CHIPS: Final[dict[AiRecipient, str]] = {
    AiRecipient.OPENAI: "Наставник — OpenAI",
    AiRecipient.ANTHROPIC: "Идеи и «Оформить» — Anthropic",
    # Запись founder-review «Предложить ответ» (#1517).
    AiRecipient.ANTHROPIC_SALES: "Ответы клиентам («Продажи») — Anthropic",
    # Тексты spec 0094 §8 (запись founder-review PR #1367).
    AiRecipient.ANTHROPIC_HELP: "Помощник — Anthropic",
    # Запись founder-review PR голоса (spec 0110 §5, #1615).
    AiRecipient.VOICE: "Голос в «Наставнике»",
    # Запись founder-review «Ответы на отзывы» (#1658).
    AiRecipient.ANTHROPIC_REVIEWS: "Ответы на отзывы — Anthropic",
}
CLOSED_TITLE: Final = "Раздел закрыт"
CLOSED_TEXT: Final = (
    "{section} открывается после вашего письменного согласия на передачу данных в {recipient}. "
    "Подписали — менеджер отметит это в «Сотрудниках»."
)
TEAM_LEGEND: Final = "Согласие на ИИ подписано:"
TEAM_HINT: Final = (
    "Согласие на ИИ: отметьте, когда у вас на руках согласие сотрудника, подписанное по пункту "
    "{points}. Без отметки раздел ему не виден. Сотрудник отозвал согласие — снимите отметку и "
    "напишите на privacy@necturn.com: удалим его данные в разделе."
)
# Пункты 4 («Помощник», spec 0094 §8), 5 («Голос», spec 0110 §8), 6 («Предложить ответ»,
# spec 0098 §7) и 8 («Ответы на отзывы», spec 0111 §4) называются, только когда у отеля есть
# их галочка: в бланке отеля без этого раздела такого пункта нет.
_TEAM_HINT_POINTS: Final = (
    (AiRecipient.ANTHROPIC_HELP, "4"),
    (AiRecipient.VOICE, "5"),
    (AiRecipient.ANTHROPIC_SALES, "6"),
    (AiRecipient.ANTHROPIC_REVIEWS, "8"),
)
TEAM_SAVED: Final = "Сохранено"
TEAM_FAILED: Final = "Не получилось — обновите страницу и попробуйте ещё раз."
RESULTS_NOTE: Final = (
    "Без отметки согласия на «Наставника» — {count} {people}: экзамен им не виден, в итогах их нет."
)


class AiConsentMissingError(AppError):
    """Отметки нет: JSON-действие отвечает 403 ERR-AUTH-003, страница — «Раздел закрыт»."""

    def __init__(self, section: AiSection) -> None:
        super().__init__(
            code=ERR_AUTH_FORBIDDEN,
            message="No consent mark for the recipient of this AI section",
            status_code=403,
        )
        self.section = section


def has(staff: StaffContext, section: AiSection) -> bool:
    """Отметка получателя раздела есть (или это суперадмин) — для меню и кнопок."""
    return staff.has_ai_consent(SECTION_RECIPIENTS[section])


def require(staff: StaffContext, section: AiSection) -> None:
    """Проверка раздела до любого вызова модели; отметки нет — `AiConsentMissingError`."""
    if has(staff, section):
        return
    logger.warning(
        "staff.ai_consent_missing",
        user_id=str(staff.user_id),
        section=section.value,
        recipient=SECTION_RECIPIENTS[section].value,
    )
    raise AiConsentMissingError(section)


def closed_context(section: AiSection) -> dict[str, str]:
    """Контекст страницы «Раздел закрыт» (`ai_consent_closed.html`)."""
    return {
        "closed_title": CLOSED_TITLE,
        "closed_text": CLOSED_TEXT.format(
            section=SECTION_TITLES[section],
            recipient=RECIPIENT_NAMES[SECTION_RECIPIENTS[section]],
        ),
    }


def team_recipients(config: TenantConfig | None) -> list[AiRecipient]:
    """Получатели, чьи разделы включены у отеля, — их галочки в «Сотрудниках» (§2.2).

    Флаги — те же, что `section_on` разделов (`mentor`, `ideas`, `memos`), выключатель
    «Предложить ответ» (`ENABLE_SALES_DRAFT`), переключатели «Помощника» (spec 0094 §2) и
    «Ответов на отзывы» (spec 0111 §4):
    модули разделов импортируют `team`, обратный импорт замкнул бы цикл."""
    if config is None:
        return []
    shown = []
    if config.mentor_enabled:
        shown.append(AiRecipient.OPENAI)
    if config.ideas_enabled or config.memos_enabled:
        shown.append(AiRecipient.ANTHROPIC)
    if config.sales_enabled and get_settings().enable_sales_draft:
        shown.append(AiRecipient.ANTHROPIC_SALES)
    if config.staff_help_enabled:
        shown.append(AiRecipient.ANTHROPIC_HELP)
    if config.mentor_enabled and config.mentor_voice_enabled:
        shown.append(AiRecipient.VOICE)
    if config.review_replies.enabled:
        shown.append(AiRecipient.ANTHROPIC_REVIEWS)
    return shown


def team_hint(recipients: list[AiRecipient]) -> str:
    """Подсказка над галочками «Сотрудников» — с пунктами бланка этого отеля."""
    points = ["2", "3", *(point for mark, point in _TEAM_HINT_POINTS if mark in recipients)]
    return TEAM_HINT.format(points=f"{', '.join(points[:-1])} или {points[-1]}")


def results_note(count: int) -> str | None:
    """Строка над «Итогами экзаменов»: сколько действующих сотрудников без отметки."""
    if not count:
        return None
    people = plural(count, "сотрудник", "сотрудника", "сотрудников")
    return RESULTS_NOTE.format(count=count, people=people)
