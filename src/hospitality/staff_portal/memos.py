"""Раздел «Служебные записки» кабинета (spec 0077 §4, §5, §9; #936, PR 4б серии).

Вкладки «Ждут меня», «Мои», «Все» (PR 4б-2) — реестр записок, их контекст, карточка и
форма черновика — `memos_card.py`, действия — `memos_actions_api.py`; объяснительные и
требования объяснения (PR 5б) — `memos_explanations.py`, `memos_demands.py`. «Моя подпись»
(PR 4б-1): привязка устройства (`platform/staff_passkey_binding`), отвязка своего
с паролем, образец подписи пальцем или снимком (`modules/memos`). Здесь — права, вкладки, контекст
«Моей подписи» и её тексты (§9 и запись founder-review PR #987); действия подписи —
`memo_signature_api.py`, плашка «Это я / Это не я» — `passkey_notice_api.py`.

«Оформить» и «Шаблоны записок» (PR 6) — `memos_format_api.py`, `memos_templates.py`.

Права (§8, docs/RBAC.md): «Моя подпись» — любой уровень, только своё (`user_id`
вошедшего в каждом вызове). Привязать устройство — во входе с «Запомнить меня» или
с телефона и не суперадмину (ADR-008 §8): иначе страница объясняет, почему, и
подписывать можно паролем. Вкладка «Шаблоны» — только менеджеру, «Архив» — только
хранителю архива (`memos_archive.py`). Раздел выключен у отеля
(`TenantConfig.memos_enabled`, умолчание `false`) — пункта меню нет, страницы и действия
отвечают 404, как неизвестный адрес.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_auth, staff_passkey_binding, staff_passkeys
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import BANQUET_KINDS
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ConfirmationMethod, ProofStatus
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.staff_portal import ai_consent, memos_texts, queue
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.checkin import format_local

# Тексты сотруднику (§9; новые — запись founder-review PR #987).
NAV_TITLE: Final = "Служебные записки"
NAV_HINT: Final = "Записки и объяснительные: подписи коллег и решение руководителя"
TABS: Final = {
    "waiting": "Ждут меня",
    "mine": "Мои",
    "all": "Все",
    "signature": "Моя подпись",
}
# «Мои поручения» (spec 0095 §5.1, #1621) — после «Все», только тому, кто давал или получал
# доработку; страница — `memos_assignments.py`.
ASSIGNMENTS_TAB: Final = "assignments"
ASSIGNMENTS_TITLE: Final = "Мои поручения"
# «Банкеты» (spec 0117 §6, #1897) — стандарты и «Новый банкет»: тому, кто их ведёт, менеджеру и
# тому, кто утверждает стандарты; страница — `memos_banquet_pages.py`.
BANQUETS_TAB: Final = "banquets"
BANQUETS_TITLE: Final = "Банкеты"
# «График банкетов» (#1902) — людям банкетных порядков и службам из настройки отеля, у которых
# других банкетных страниц нет; страница — `memos_calendar.py`.
CALENDAR_TAB: Final = "calendar"
CALENDAR_TITLE: Final = "График банкетов"
# Вкладка реестра → ящик модуля (§5); «Моя подпись» — своя страница.
BOXES: Final = {
    "waiting": memos_api.MemoBox.WAITING,
    "mine": memos_api.MemoBox.MINE,
    "all": memos_api.MemoBox.ALL,
}
SIGNATURE_INTRO: Final = (
    "Настройте подпись один раз. Дальше каждую подпись вы подтверждаете лицом или "
    "отпечатком на этом устройстве."
)
BIND_TEXT: Final = (
    "Телефон попросит Face ID, отпечаток или код блокировки. Ваше лицо и отпечаток остаются "
    "в телефоне: кабинет получает только отметку „владелец подтвердил“."
)
BIND_WARNING: Final = "Только свой телефон — не компьютер стойки."
NO_KEY_TEXT: Final = (
    "Это устройство не умеет подтверждать лицом или отпечатком. Подписывать можно паролем кабинета."
)
NOT_REMEMBERED_TEXT: Final = (
    "Привязать можно только своё устройство. Войдите на нём с галочкой „Запомнить меня“ — "
    "или подписывайте паролем кабинета."
)
SUPERADMIN_TEXT: Final = (
    "Вход суперадмина не привязывает устройство — подписывайте паролем кабинета."
)
DEVICES_EMPTY: Final = "Устройств нет — подписывать можно паролем кабинета."
SAMPLE_TEXT: Final = "Этот образец будет стоять в записках рядом с вашим именем."
# Два способа задать образец (§4.1, #1881) и экран снимка; ключи — в шаблоне memo_signature.html.
SAMPLE_WAYS: Final = {"draw": "Расписаться пальцем", "photo": "Загрузить фото подписи"}
PHOTO_TEXTS: Final = {
    "hint": (
        "Распишитесь тёмной ручкой на белом листе без линеек и сфотографируйте или отсканируйте."
    ),
    "privacy": "Фото остаётся на вашем устройстве: в кабинет уходит только сама подпись.",
    "pick": "Выбрать фото",
    "again": "Другое фото",
    "rotate": "Повернуть",
    "frame": "В рамке — то, что станет подписью. Захватилось лишнее — потяните рамку за угол.",
    "clean": "Очистка фона: слабее — сильнее",
    "result": "Так подпись встанет в записку",
}
# Выбор файла — без HEIC: iPhone тогда сам отдаёт JPEG (как у вложений, `memos_attachments.ACCEPT`).
PHOTO_ACCEPT: Final = "image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp"
# Ответы действий — показывает static/memo_signature.js по коду и причине отказа.
MESSAGES: Final = {
    "bound": "Устройство привязано: «{label}».",
    "bind_failed": "Не получилось привязать устройство. Попробуйте ещё раз.",
    "password": "Пароль не подошёл.",
    "too_many_attempts": "Слишком много попыток. Подождите и попробуйте снова.",
    "limit": "Привязано уже 5 устройств — отвяжите одно, чтобы добавить новое.",
    "already_bound": "Это устройство уже привязано.",
    "not_remembered": NOT_REMEMBERED_TEXT,
    "platform_admin": SUPERADMIN_TEXT,
    "sample_saved": "Образец сохранён.",
    "sample_empty": "Распишитесь в рамке, потом сохраните.",
    # Замена образца — с паролем кабинета (sec#35); первый образец — без пароля.
    "sample_password": "Чтобы заменить образец, введите пароль кабинета.",
    # Снимок подписи (§4.1). Причины `not_image`, `too_large`, `blank`, `solid` присылает и сервер.
    "photo_missing": "Сначала выберите фото подписи.",
    "photo_pdf": "PDF здесь не подойдёт. Загрузите фото или картинку.",
    "photo_not_image": (
        "Этот файл не открылся. Загрузите фото или картинку — JPG или PNG. Снимок с iPhone "
        "в формате HEIC проще загрузить с самого телефона."
    ),
    "photo_not_found": "Не нашли подпись на фото — обведите её рамкой.",
    "photo_blank": "Подписи не видно. Сделайте очистку фона слабее или снимите ближе и светлее.",
    "photo_solid": "Вместо подписи — пятно. Сдвиньте рамку или сделайте очистку фона сильнее.",
    "photo_too_large": "Картинка слишком большая. Сделайте рамку меньше или возьмите другое фото.",
    "failed": "Не получилось. Попробуйте ещё раз.",
}

# Счётчик «Ждут меня» у пункта меню: больше — «99+», как у очереди заявок.
WAITING_CAP: Final = 99

any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)


def section_on(config: TenantConfig | None) -> bool:
    """Раздел включён у отеля (флаг тенанта, §2); отель без конфига — нет."""
    return config is not None and config.memos_enabled


async def require_section(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля с включённым разделом; выключен — 404, как неизвестный адрес."""
    config = await queue.tenant_config(staff)
    if config is None or not section_on(config):
        raise HTTPException(status_code=404)
    return config


def format_switched_on(config: TenantConfig) -> bool:
    """«Оформить» у отеля: переключатель на «Разделах отеля» (spec 0094 §2) и модель
    назначения `memos` на деплойменте — без согласия конкретного сотрудника."""
    return config.memo_format_enabled and bool(get_settings().llm_model_memos)


def format_on(staff: StaffContext, config: TenantConfig) -> bool:
    """Кнопка «Оформить» (§7): переключатель и модель отеля, у автора — отметка согласия
    на Anthropic (spec 0082); действие проверяет то же само."""
    return format_switched_on(config) and ai_consent.has(staff, AiSection.MEMO_FORMAT)


def confirmation_parts(  # noqa: PLR0913 — поля доказательства, у листа и у требования свои
    method: ConfirmationMethod,
    status: ProofStatus | None,
    *,
    password_reset_at: datetime | None,
    key_reset_revoked_at: datetime | None,
    key_bound_after_reset_at: datetime | None,
    mismatch: str,
    zone: tzinfo,
) -> tuple[str, str]:
    """Способ подтверждения и оговорка о сбросе пароля (пусто — её нет) — одними словами у
    строки листа подписей, у печати и у получения требования (§9, §4): сбросить пароль мог
    руководитель, и строка обязана это назвать (#1201). `mismatch` — текст «не сходится»."""

    def day(moment: datetime) -> str:
        return format_local(moment, zone)[:10]

    if method is ConfirmationMethod.PASSWORD:
        if password_reset_at is None:
            return memos_texts.BY_PASSWORD, ""
        return (
            memos_texts.BY_PASSWORD,
            memos_texts.PASSWORD_WAS_RESET.format(day=day(password_reset_at)),
        )
    if status is ProofStatus.DISOWNED:
        how = memos_texts.BY_DISOWNED
    elif status is not ProofStatus.VERIFIED:
        return mismatch, ""
    elif key_reset_revoked_at is not None:
        how = memos_texts.BY_RESET_REVOKED.format(day=day(key_reset_revoked_at))
    else:
        how = memos_texts.BY_DEVICE
    if key_bound_after_reset_at is None:
        return how, ""
    return how, memos_texts.KEY_AFTER_RESET.format(day=day(key_bound_after_reset_at))


def confirmation_line(parts: tuple[str, str], confirmed_at: datetime, zone: tzinfo) -> str:
    """`confirmation_parts` строкой экрана: способ, дата и время по поясу отеля, оговорка."""
    how, caveat = parts
    line = f"{how}, {format_local(confirmed_at, zone)}"
    return f"{line}; {caveat}" if caveat else line


def sees_banquets(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Вкладка «Банкеты»: у отеля включён флаг выплат и задан хотя бы один банкетный порядок."""
    return (
        config is not None
        and config.memo_payout_routes_enabled
        and any(route.kind in BANQUET_KINDS for route in config.memo_routes)
        and memos_api.sees_standards(staff, config)
    )


def manages_templates(staff: StaffContext) -> bool:
    """«Шаблоны записок» (§8) — только менеджер отеля."""
    return staff.role_key is StaffRole.MANAGER


def base_path(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/memos"


def card_href(staff: StaffContext, memo_id: uuid.UUID) -> str:
    return f"{base_path(staff.tenant_slug)}/{memo_id}"


def demand_href(staff: StaffContext, demand_id: uuid.UUID) -> str:
    return f"{base_path(staff.tenant_slug)}/demands/{demand_id}"


def confirm_context(staff: StaffContext) -> dict[str, Any]:
    """Окно подтверждения (`_memo_confirm.html`) и ответы действий для JS."""
    return {
        "memos_api": f"/staff/{staff.tenant_slug}/api/memos",
        "confirm_messages": memos_texts.MESSAGES,
        "signature_href": f"{base_path(staff.tenant_slug)}/signature",
    }


def bind_refusal(staff: StaffContext, user_agent: str) -> str | None:
    """Почему этой сессии нельзя привязать устройство — текст сотруднику; None — можно.

    Условие — `staff_passkey_binding.binding_refusal`, то же, что у действий: здесь —
    чтобы страница объяснила заранее, а не отказом после пароля."""
    reason = staff_passkey_binding.binding_refusal(staff, user_agent)
    return None if reason is None else MESSAGES[reason]


def strokes_points(strokes: memos_api.SignatureStrokes) -> list[str]:
    """Штрихи образца — атрибутом `points` у `<polyline>`: целые числа, без разметки."""
    return [" ".join(f"{x},{y}" for x, y in stroke) for stroke in strokes.strokes]


def sample_view(drawing: memos_api.SignatureDrawing) -> dict[str, Any]:
    """Образец для макросов `_memo_signature_svg.html`: штрихи — `points`, снимок — `picture`,
    `data:`-адрес PNG, собранного сервером (§4.1); ссылки на файл подписи нет нигде."""
    if isinstance(drawing, memos_api.SignatureImage):
        encoded = base64.b64encode(drawing.png).decode("ascii")
        return {
            "picture": f"data:image/png;base64,{encoded}",
            "width": drawing.width,
            "height": drawing.height,
        }
    return {"points": strokes_points(drawing)}


async def tabs_context(staff: StaffContext, tab: str | None) -> dict[str, Any]:
    """Полоса вкладок (`_memo_tabs.html`); `tab` None — страница записи, ни одна не текущая."""
    path = base_path(staff.tenant_slug)
    tabs = dict(TABS)
    if tab == ASSIGNMENTS_TAB or await memos_api.has_assignments(staff):
        signature = tabs.pop("signature")
        tabs[ASSIGNMENTS_TAB] = ASSIGNMENTS_TITLE
        tabs["signature"] = signature
    config = await queue.tenant_config(staff)
    if sees_banquets(staff, config):
        tabs[BANQUETS_TAB] = BANQUETS_TITLE
    if config is not None and memos_api.sees_calendar(staff, config):
        tabs[CALENDAR_TAB] = CALENDAR_TITLE
    if manages_templates(staff):
        tabs["templates"] = memos_texts.TEMPLATES_TAB
    # Отметка хранителя — на членстве, в сессии её нет: читается по базе (spec 0088 §3).
    if await memos_api.is_archive_keeper(staff):
        tabs["archive"] = memos_texts.ARCHIVE_TAB
    return {
        "tenant_name": staff.tenant_name,
        "tab": tab,
        "tabs": [
            {"key": key, "title": title, "href": f"{path}/{key}"} for key, title in tabs.items()
        ],
        "hint": NAV_HINT,
    }


async def signature_page(
    staff: StaffContext, config: TenantConfig, user_agent: str
) -> dict[str, Any]:
    """Контекст вкладки «Моя подпись» (шаблон `memo_signature.html`); `user_agent` —
    заголовок запроса страницы: с телефона привязка открыта и без «Запомнить меня»."""
    context = await tabs_context(staff, "signature")
    context["api"] = f"/staff/{staff.tenant_slug}/api/memos/signature"
    context.update(await _signature_context(staff, config.tzinfo, user_agent))
    return context


async def waiting_count(staff: StaffContext, config: TenantConfig | None) -> int:
    """Число «Ждут меня» у пункта меню (§5): подписать, решить и получить требование;
    раздел выключен — 0."""
    if not section_on(config):
        return 0
    box = memos_api.MemoBox.WAITING
    return len(await memos_api.list_memos(staff, box)) + len(
        await memos_api.list_demands(staff, box)
    )


async def _signature_context(staff: StaffContext, zone: tzinfo, user_agent: str) -> dict[str, Any]:
    """«Моя подпись»: привязанные устройства, образец и можно ли привязать это."""
    devices = await staff_passkeys.list_passkeys(staff.user_id)
    sample = await memos_api.current_signature_sample(staff)
    return {
        "intro": SIGNATURE_INTRO,
        "bind_text": BIND_TEXT,
        "bind_warning": BIND_WARNING,
        "bind_refusal": bind_refusal(staff, user_agent),
        "no_key_text": NO_KEY_TEXT,
        "devices_empty": DEVICES_EMPTY,
        "sample_text": SAMPLE_TEXT,
        "sample_ways": SAMPLE_WAYS,
        "photo": PHOTO_TEXTS,
        "photo_accept": PHOTO_ACCEPT,
        # Строка подписи, какой её увидят в записке: имя, рисунок, время.
        "signer_name": staff.display_name,
        "signed_example": format_local(utc_now(), zone),
        "messages": MESSAGES,
        "devices": [
            {
                "id": str(device.id),
                "label": device.device_label,
                "created": format_local(device.created_at, zone)[:10],
                "last_used": (
                    format_local(device.last_used_at, zone)[:10] if device.last_used_at else None
                ),
            }
            for device in devices
        ],
        "sample": sample_view(sample.drawing) if sample is not None else None,
    }
