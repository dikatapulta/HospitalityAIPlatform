"""«Помощник» кабинета персонала — экран (spec 0094 §2, §4, §6–§8; PR 3 серии).

Кнопка «?» — в шапке телефона рядом с колокольчиком и в шапке бокового меню компьютера,
панель — окно каркаса на любой странице отеля, там же плашка «Провести по шагам» (§12)
(`layout.html`; контекст — `layout_context` из `pages.hotel_page`). Вопрос —
`staff_help_api.py`, ход вопроса — `ai/staff_help/ask.py`. Кнопка есть, когда у отеля
включён переключатель «Помощник» (блок «ИИ-помощники» на «Разделах отеля»), на деплойменте
задана модель `LLM_MODEL_STAFF_HELP` и у сотрудника есть отметка согласия `anthropic_help`
(суперадмину она не нужна, spec 0082 §2.2). Разговор живёт в браузере (`static/staff_help.js`,
`sessionStorage` под ключом с `user_id`), сервер его не хранит (§6).

Тексты — запись founder-review PR #1367; «Не знаю» и «Сейчас недоступен» — постоянные
тексты сервера из `ai/staff_help/ask.py`, второй копии здесь нет.
"""

from __future__ import annotations

import uuid
from datetime import timedelta, tzinfo
from typing import Any, Final

from hospitality.ai.staff_help import ask, unanswered
from hospitality.ai.staff_help.models import QUESTION_MAX_CHARS
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import ai_consent, memos
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.checkin import format_local

logger = get_logger(module=__name__)

# Панель (spec 0094 §8).
BUTTON_TITLE: Final = "Помощник — спросите, как что сделать в кабинете"
PANEL_TITLE: Final = "Помощник"
NEW_CHAT: Final = "Новый разговор"
GREETING: Final = (
    "Здравствуйте! Помогу разобраться с кабинетом. Спросите своими словами — например, "
    "«как подписать записку» или «почему не привязывается телефон». Отвечаю по справке и "
    "показываю, где нужная кнопка."
)
FIELD_LABEL: Final = "Ваш вопрос"
ASK_BUTTON: Final = "Спросить"
BUSY_TEXT: Final = "Ищу в справке…"
PRIVACY_HINT: Final = "Вопрос уходит в ИИ Anthropic (США). Не пишите имена гостей и коллег."
SHOW_WHERE: Final = "Показать, где это"
# Потолок отеля (ERR-AI-002) и 50 вопросов сотрудника (ERR-HELP-001) — один текст.
DONE_FOR_TODAY: Final = (
    "На сегодня помощник отвечать закончил — продолжим завтра. Пока спросите коллегу или менеджера."
)
HINT_NOT_FOUND: Final = "Не нашёл эту кнопку на странице — спросите помощника ещё раз."
# «Провести по шагам» (§12, #1780; показ основателю 24.12 файлом через диспетчера). Шаги —
# `ai/staff_help/tours.py`.
TOUR_BUTTON: Final = "Провести по шагам"
TOUR_COUNT: Final = "Шаг {n} из {total}"
TOUR_NEXT: Final = "Далее"
TOUR_DONE: Final = "Готово"
TOUR_CLOSE: Final = "Закрыть"

# Блок «ИИ-помощники» на «Разделах отеля» и строка менеджеру в «Сотрудниках» (§2).
AI_TITLE: Final = "ИИ-помощники"
AI_SUB: Final = (
    "Включает Исполнитель по договору с отелем. Сотрудник видит помощника, только если "
    "менеджер отметил его согласие в «Сотрудниках»."
)
AI_HELP_LABEL: Final = (
    "Помощник — отвечает сотрудникам, как пользоваться кабинетом, и показывает нужную кнопку"
)
AI_FORMAT_LABEL: Final = "Оформить — ИИ приводит текст служебной записки к деловой форме"
AI_REVIEWS_LABEL: Final = (
    "Ответы на отзывы — ИИ пишет черновик ответа на отзыв с площадки, публикует сотрудник"
)
SERVER_OFF: Final = "Выключено на сервере"
TEAM_STATE: Final = (
    "ИИ-помощники: «Помощник» — {help}, «Оформить» — {format}. Включает и выключает Исполнитель."
)
_STATE_WORD: Final = {True: "включён", False: "выключен"}

# Страница суперадмина «Без ответа» (§6).
UNANSWERED_TITLE: Final = "Помощник: вопросы без ответа"
UNANSWERED_SUB: Final = (
    "Вопросы сотрудников, на которые в справке не нашлось ответа, за {days}. Имён нет — только "
    "текст и дата."
)
UNANSWERED_EMPTY: Final = "Вопросов без ответа нет."
# Больше строк страница не показывает: справку дописывают по частым вопросам, не по всем.
UNANSWERED_LIMIT: Final = 500

STORAGE_PREFIX: Final = "staff-help:"


def model_set() -> bool:
    """Модель назначения `staff_help` задана на деплойменте (ADR-024)."""
    return bool(get_settings().llm_model_staff_help)


def switched_on(config: TenantConfig | None) -> bool:
    """«Помощник» у отеля: переключатель «ИИ-помощники» и модель на деплойменте."""
    return config is not None and config.staff_help_enabled and model_set()


def available(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Кнопка этому сотруднику: «Помощник» у отеля и его отметка `anthropic_help`."""
    return switched_on(config) and ai_consent.has(staff, AiSection.STAFF_HELP)


def layout_context(staff: StaffContext, config: TenantConfig | None) -> dict[str, Any] | None:
    """Кнопка и панель каркаса; `None` — кнопки нет."""
    if not available(staff, config):
        return None
    return {
        "endpoint": f"/staff/{staff.tenant_slug}/api/help/ask",
        # Ключ разговора во вкладке: сменился вошедший — прежний разговор стирается (§6).
        "storage_key": f"{STORAGE_PREFIX}{staff.user_id}",
        "button_title": BUTTON_TITLE,
        "title": PANEL_TITLE,
        "new_chat": NEW_CHAT,
        "greeting": GREETING,
        "field_label": FIELD_LABEL,
        "ask": ASK_BUTTON,
        "busy": BUSY_TEXT,
        "privacy": PRIVACY_HINT,
        "show_where": SHOW_WHERE,
        "done_for_today": DONE_FOR_TODAY,
        "unavailable": ask.UNAVAILABLE_TEXT,
        "not_found": HINT_NOT_FOUND,
        "tour_button": TOUR_BUTTON,
        "tour_count": TOUR_COUNT,
        "tour_next": TOUR_NEXT,
        "tour_done": TOUR_DONE,
        "tour_close": TOUR_CLOSE,
        "question_max": QUESTION_MAX_CHARS,
        "history_max": ask.HISTORY_MAX_TURNS,
        "answer_max": ask.ANSWER_MAX_CHARS,
    }


def ai_helpers_context(staff: StaffContext, config: TenantConfig | None) -> dict[str, Any]:
    """Блок «ИИ-помощники» экрана «Разделы отеля» (только суперадмин)."""
    helper = config is not None and config.staff_help_enabled
    formatter = config is None or config.memo_format_enabled
    return {
        "title": AI_TITLE,
        "sub": AI_SUB,
        "server_off": SERVER_OFF,
        "endpoint": f"/staff/{staff.tenant_slug}/api/sections/ai",
        "unanswered_href": f"/staff/{staff.tenant_slug}/help/unanswered",
        "unanswered_label": UNANSWERED_TITLE,
        "rows": [
            {"key": "staff_help", "label": AI_HELP_LABEL, "checked": helper, "model": model_set()},
            {
                "key": "memo_format",
                "label": AI_FORMAT_LABEL,
                "checked": formatter,
                "model": bool(get_settings().llm_model_memos),
            },
            {
                "key": "reviews",
                "label": AI_REVIEWS_LABEL,
                "checked": config is not None and config.review_replies.enabled,
                "model": bool(get_settings().llm_model_reviews),
            },
        ],
    }


def team_state(config: TenantConfig | None) -> str:
    """Строка менеджеру над галочками согласия: что из ИИ-помощников работает у отеля."""
    formatter = memos.section_on(config) and config is not None and memos.format_switched_on(config)
    return TEAM_STATE.format(help=_STATE_WORD[switched_on(config)], format=_STATE_WORD[formatter])


async def store_ai_helpers(
    tenant_id: uuid.UUID,
    *,
    staff_help: bool,
    memo_format: bool,
    reviews: bool,
    actor_user_id: uuid.UUID,
) -> TenantConfig:
    """Записать все переключатели (канон правки — `mutate_tenant_config`); вернуть конфиг."""
    before: tuple[bool, ...] | None = None

    def mutate(config: TenantConfig) -> TenantConfig:
        nonlocal before
        before = _switches(config)
        return config.model_copy(
            update={
                "staff_help_enabled": staff_help,
                "memo_format_enabled": memo_format,
                "review_replies": config.review_replies.model_copy(update={"enabled": reviews}),
            }
        )

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info(
        "ai_helpers_updated",
        tenant_id=str(tenant_id),
        user_id=str(actor_user_id),
        before=before,
        after=_switches(updated),
    )
    return updated


def _switches(config: TenantConfig) -> tuple[bool, ...]:
    return (config.staff_help_enabled, config.memo_format_enabled, config.review_replies.enabled)


async def unanswered_context(zone: tzinfo) -> dict[str, Any]:
    """Страница «Без ответа» текущего отеля (внутри `tenant_context`, P-4); дата — по отелю."""
    days = get_settings().messages_retention_days
    rows = await unanswered.list_unanswered(
        created_after=utc_now() - timedelta(days=days), limit=UNANSWERED_LIMIT
    )
    return {
        "title": UNANSWERED_TITLE,
        "page_sub": UNANSWERED_SUB.format(days=f"{days} {plural(days, 'день', 'дня', 'дней')}"),
        "empty": UNANSWERED_EMPTY,
        "rows": [
            {"question": row.question, "created": format_local(row.created_at, zone)}
            for row in rows
        ],
    }
