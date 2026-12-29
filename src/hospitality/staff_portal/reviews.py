"""Раздел «Ответы на отзывы» (spec 0111 §4, этап 1; #1658): права, контексты страниц, настройки.

Сотрудник вставляет отзыв с любой площадки, ИИ пишет черновик ответа (`ai/review_reply.py`),
сотрудник правит, копирует и публикует сам (P-9): отсюда на площадку не уходит ничего и ничего
не хранится. Страницы — `reviews_pages.py`, действия — `reviews_api.py`.

Кому раздел открыт: менеджеру отеля — по уровню, остальным — с отметкой `reviews_access` на
членстве, её ставит менеджер в «Сотрудниках» (`platform/staff_reviews_access.py`). Суперадмину
раздела нет: ответ отеля — дело отеля, а не оператора. Поверх — отметка согласия на Anthropic
(`ai_consent`, пункт 7 бланка): без неё черновик закрыт, а «Настройки» менеджеру — нет: из них
модели ничего не уходит. Тексты — записи founder-review PR #1659 и этого PR.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import HTTPException, Request

from hospitality.ai.review_reply import (
    NOTE_MAX_CHARS,
    PLATFORM_RULES,
    REVIEW_MAX_CHARS,
    ReviewPlatform,
)
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.models import MembershipStatus, StaffAction, StaffRole, UserStatus
from hospitality.platform.review_replies_config import (
    MAX_CONTACT_LINE_CHARS,
    MAX_FORBIDDEN,
    MAX_FORBIDDEN_CHARS,
    MAX_SAMPLE_CHARS,
    MAX_SAMPLES,
    MAX_SIGNATURE_CHARS,
    ReviewRepliesConfig,
    ReviewReplySettings,
)
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import TenantMemberView
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import ai_consent, queue
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.browser import require_json_same_origin

logger = get_logger(module=__name__)

NAV_TITLE: Final = "Ответы на отзывы"
DRAFT_TAB: Final = "Ответ"
SETTINGS_TAB: Final = "Настройки"

# Экран черновика. Надписи полей, кнопок и двух ошибок показаны основателю 18.12 (запись PR #1659).
DRAFT_TEXTS: Final[dict[str, str]] = {
    "sub": "ИИ напишет черновик ответа. Проверяете и публикуете его вы.",
    "review": "Текст отзыва",
    "review_hint": "Вставьте отзыв с площадки. Имя гостя и имена сотрудников уберите",
    "platform": "Площадка",
    "rating": "Оценка гостя",
    "rating_none": "Не указана",
    "note": "Что уже сделано по жалобе",
    "note_hint": (
        "Например: кондиционер починили в тот же день. Сам ИИ ничего не придумает и не пообещает"
    ),
    "privacy": "Отзыв и ваша заметка уходят в ИИ Anthropic (США).",
    "run": "Написать ответ",
    "result": "Черновик. Проверьте и поправьте — на площадку его вставляете вы",
    # Не `copy`: в шаблоне `texts.copy` — метод словаря, а не надпись.
    "copy_button": "Скопировать",
    "another": "Другой вариант",
    "no_model": "ИИ для ответов на сервере не подключён — черновик сейчас не написать.",
}
DRAFT_MESSAGES: Final[dict[str, str]] = {
    "busy": "Пишу ответ…",
    "failed": "Не получилось написать ответ. Попробуйте ещё раз через минуту",
    "budget": "Лимит ответов на сегодня исчерпан",
    "empty": "Сначала вставьте текст отзыва.",
    "review-long": f"Отзыв длиннее {REVIEW_MAX_CHARS} знаков. Сократите его и попробуйте ещё раз.",
    "note-long": f"«Что уже сделано» длиннее {NOTE_MAX_CHARS} знаков. Напишите короче.",
    "session": "Сессия истекла — войдите заново.",
    "consent": "Нужна отметка вашего согласия на ИИ — её ставит менеджер в «Сотрудниках».",
    "edited": "Вы правили черновик. Заменить его новым?",
    "copied": "Скопировано.",
    "not-copied": "Скопировать не получилось — текст выделен, скопируйте его сами.",
}
# Названия площадок для сотрудника; в запрос модели идёт `PlatformRules.title`.
PLATFORM_TITLES: Final[dict[ReviewPlatform, str]] = {
    ReviewPlatform.BOOKING: "Booking",
    ReviewPlatform.GOOGLE: "Google",
    ReviewPlatform.TWOGIS: "2ГИС",
    ReviewPlatform.YANDEX: "Яндекс",
    ReviewPlatform.OSTROVOK: "Ostrovok",
    ReviewPlatform.TRIPADVISOR: "Tripadvisor",
    ReviewPlatform.OTHER: "Другая площадка",
}

SETTINGS_TEXTS: Final[dict[str, str]] = {
    "sub": "Действуют для всех, кто пишет ответы. Меняет менеджер отеля.",
    "signature": "Подпись под ответом",
    "signature_hint": "Ставится сама, на языке ответа.",
    "forbidden": "Чего не писать",
    "forbidden_hint": (
        f"По одному запрету в строке, не больше {MAX_FORBIDDEN}. Например: не упоминать ремонт "
        "бассейна. Обещать скидки и возврат денег ИИ и так не будет."
    ),
    "contact": "Как с вами связаться",
    "contact_hint": (
        "Необязательно. Ставится перед подписью в каждый ответ, кроме Ostrovok: там контакты "
        "отеля запрещены. Строку со ссылкой не пропускает и Яндекс."
    ),
    "samples": "Образцы ответов",
    "samples_hint": (
        f"До {MAX_SAMPLES} ваших удачных ответов: ИИ возьмёт из них тон, но не факты. Имена гостей "
        "и сотрудников уберите."
    ),
    "sample_review": "Отзыв",
    "sample_reply": "Ваш ответ",
    "sample_add": "Добавить образец",
    "sample_delete": "Удалить образец",
    "save": "Сохранить",
}
SETTINGS_MESSAGES: Final[dict[str, str]] = {
    "saved": "Сохранено.",
    "failed": "Не сохранилось. Попробуйте ещё раз.",
    "session": "Сессия истекла — войдите заново.",
    "signature": "Заполните подпись на всех трёх языках.",
    "forbidden-many": f"Запретов больше {MAX_FORBIDDEN}. Оставьте главные.",
    "forbidden-long": f"Один из запретов длиннее {MAX_FORBIDDEN_CHARS} знаков. Напишите короче.",
    "sample-empty": "В образце нужны и отзыв, и ответ. Заполните оба поля или удалите образец.",
    "sample-long": f"Отзыв или ответ в образце длиннее {MAX_SAMPLE_CHARS} знаков. Сократите.",
}
_SIGNATURE_LANGUAGES: Final = (("ru", "Русский"), ("kk", "Қазақша"), ("en", "English"))

TEAM_NOTE: Final = "отвечает на отзывы"
TEAM_SET: Final = "Дать отвечать на отзывы"
TEAM_REMOVE: Final = "Снять доступ к отзывам"
TEAM_CONFIRM: Final = (
    "{name} увидит раздел «Ответы на отзывы»: ИИ пишет черновик, человек проверяет его и "
    "публикует на площадке от имени отеля. Ещё нужна отметка согласия на ИИ."
)
TEAM_CONFIRM_REMOVE: Final = (
    "Снять доступ к отзывам? {name} больше не увидит раздел «Ответы на отзывы»."
)

_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)
_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)


def section_on(config: TenantConfig | None) -> bool:
    """Раздел включён у отеля (`review_replies.enabled`); отель без конфига — нет."""
    return config is not None and config.review_replies.enabled


def model_set() -> bool:
    """Модель назначения `reviews` задана на деплойменте (ADR-024)."""
    return bool(get_settings().llm_model_reviews)


def is_manager(staff: StaffContext) -> bool:
    """Менеджер отеля; суперадмин входит с тем же уровнем, но раздел не его."""
    return staff.role_key is StaffRole.MANAGER and not staff.is_platform_admin


def has_access(staff: StaffContext) -> bool:
    return is_manager(staff) or (staff.reviews_access and not staff.is_platform_admin)


def nav_visible(staff: StaffContext) -> bool:
    """Пункт меню: менеджеру — всегда (там «Настройки»), остальным — ещё и с отметкой согласия."""
    return is_manager(staff) or (has_access(staff) and ai_consent.has(staff, AiSection.REVIEWS))


async def require_section(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля, если раздел включён и открыт сотруднику; иначе 404."""
    config = await queue.tenant_config(staff)
    if config is None or not section_on(config) or not has_access(staff):
        raise HTTPException(status_code=404)
    return config


async def require_settings(staff: StaffContext) -> TenantConfig:
    """Вкладка «Настройки» — менеджеру отеля; остальным, у кого раздел есть, — 404."""
    config = await require_section(staff)
    if not is_manager(staff):
        raise HTTPException(status_code=404)
    return config


async def draft_action(request: Request) -> tuple[StaffContext, TenantConfig]:
    """Действие черновика: CSRF-щит, любой уровень, раздел и отметка согласия — до модели."""
    require_json_same_origin(request)
    staff = await _any_role(request)
    config = await require_section(staff)
    ai_consent.require(staff, AiSection.REVIEWS)
    return staff, config


async def settings_action(request: Request) -> StaffContext:
    """«Сохранить» настроек: CSRF-щит, менеджер, раздел включён."""
    require_json_same_origin(request)
    staff = await _manager_role(request)
    await require_settings(staff)
    return staff


def _tabs(staff: StaffContext, current: str) -> dict[str, Any]:
    base = f"/staff/{staff.tenant_slug}/reviews"
    tabs = [
        {"key": "draft", "title": DRAFT_TAB, "href": base},
        {"key": "settings", "title": SETTINGS_TAB, "href": f"{base}/settings"},
    ]
    # Сотруднику без «Настроек» одна вкладка ни к чему.
    return {
        "tenant_name": staff.tenant_name,
        "title": NAV_TITLE,
        "tab": current,
        "tabs": tabs if is_manager(staff) else [],
    }


def draft_context(staff: StaffContext) -> dict[str, Any]:
    """Страница черновика. Согласия нет — вместо формы «Раздел закрыт», вкладки остаются."""
    consent = ai_consent.has(staff, AiSection.REVIEWS)
    return {
        **_tabs(staff, "draft"),
        "closed": None if consent else ai_consent.closed_context(AiSection.REVIEWS),
        "endpoint": f"/staff/{staff.tenant_slug}/api/reviews/draft",
        "texts": DRAFT_TEXTS,
        "messages": DRAFT_MESSAGES,
        "model_set": model_set(),
        "review_max": REVIEW_MAX_CHARS,
        "note_max": NOTE_MAX_CHARS,
        "platforms": [
            {"key": key.value, "title": title, "rating_max": PLATFORM_RULES[key].rating_max}
            for key, title in PLATFORM_TITLES.items()
        ],
        "rating_max": max(rules.rating_max for rules in PLATFORM_RULES.values()),
    }


def settings_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    settings = config.review_replies
    return {
        **_tabs(staff, "settings"),
        "endpoint": f"/staff/{staff.tenant_slug}/api/reviews/settings",
        "texts": SETTINGS_TEXTS,
        "messages": SETTINGS_MESSAGES,
        "signatures": [
            {"key": key, "title": title, "value": getattr(settings.signature, key)}
            for key, title in _SIGNATURE_LANGUAGES
        ],
        "forbidden": "\n".join(settings.forbidden),
        "contact_line": settings.contact_line or "",
        "samples": settings.samples,
        "limits": {
            "signature": MAX_SIGNATURE_CHARS,
            "contact": MAX_CONTACT_LINE_CHARS,
            "forbidden": MAX_FORBIDDEN,
            "forbidden_chars": MAX_FORBIDDEN_CHARS,
            "samples": MAX_SAMPLES,
            "sample_chars": MAX_SAMPLE_CHARS,
        },
    }


async def save_settings(staff: StaffContext, settings: ReviewReplySettings) -> None:
    """«Сохранить»: настройки целиком, флаг раздела не трогается. Строка журнала — той же
    транзакцией, сессия — в контексте отеля (журнал под RLS; канон `memos_templates`)."""

    def mutate(config: TenantConfig) -> TenantConfig:
        # Не `model_dump`: значения уже проверены схемой, вложенные модели остаются моделями.
        values = {name: getattr(settings, name) for name in ReviewReplySettings.model_fields}
        updated = ReviewRepliesConfig(enabled=config.review_replies.enabled, **values)
        return config.model_copy(update={"review_replies": updated})

    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            await mutate_tenant_config(session, staff.tenant_id, mutate)
            record_staff_action(
                session, staff.actor(), StaffActionRecord(action=StaffAction.REVIEW_SETTINGS_SAVED)
            )
    # Без текстов настроек: только сколько чего и кто (P-10).
    logger.info(
        "staff.review_settings_saved",
        forbidden=len(settings.forbidden),
        samples=len(settings.samples),
        contact=settings.contact_line is not None,
        user_id=str(staff.user_id),
    )


def team_note(member: TenantMemberView, *, active: bool) -> str | None:
    """Пометка в «Сотрудниках»; менеджеру раздел открыт уровнем — отмечать нечего."""
    if not active or not member.reviews_access or member.role_key is StaffRole.MANAGER:
        return None
    return TEAM_NOTE


def team_actions(member: TenantMemberView, *, section: bool) -> list[dict[str, str]]:
    """Кнопка менеджера у карточки (вызывающий уже отсёк суперадмина): дать доступ —
    действующему и при включённом разделе, снять — и при выключенном."""
    if (
        member.membership_status is not MembershipStatus.ACTIVE
        or member.role_key is StaffRole.MANAGER
    ):
        return []
    if member.reviews_access:
        access, label, confirm = "", TEAM_REMOVE, TEAM_CONFIRM_REMOVE
    elif section and member.user_status is UserStatus.ACTIVE:
        access, label, confirm = "on", TEAM_SET, TEAM_CONFIRM
    else:
        return []
    return [{"access": access, "label": label, "confirm": confirm.format(name=member.display_name)}]
