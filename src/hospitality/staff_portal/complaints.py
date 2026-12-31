"""Раздел «Жалобы» (spec 0119 §7; #1938): список, дело и форма «Записать жалобу» — что показать
и какими словами.

Дело живёт в модуле `feedback`. Кому раздел открыт — `complaint_rights.py`, страницы —
`complaints_pages.py`, действия — `complaints_api.py`, вкладка «Отчёт» — `complaint_report.py`,
карточка в очереди и на «Обзоре» — `complaint_cards.py`. Слова гостя в лог не идут.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any, Final

from fastapi import HTTPException

from hospitality.channels.common.store import load_conversation_request_ids
from hospitality.channels.web.complaint.hotel import form_is_on
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.staff_portal import complaint_rights as rights
from hospitality.staff_portal import conversations, queue
from hospitality.staff_portal.new_request import ROOM_NUMBER_MAX_LENGTH, SUMMARY_MAX_LENGTH

TAB_OPEN: Final = "open"
TAB_CLOSED: Final = "closed"
TAB_REPORT: Final = "report"
PAGE_SIZE: Final = 50
PREVIEW_CHARS: Final = 140

Source = feedback_api.ComplaintSource
State = feedback_api.ComplaintState
Answer = feedback_api.ComplaintAnswer

STATE_LABELS: Final[dict[feedback_api.ComplaintState, str]] = {
    State.NEW: "Новая",
    State.IN_PROGRESS: "В работе",
    State.RESOLVED: "Решена",
    State.CANCELLED: "Отменена",
}
# Цвет метки — классы `.badge-<статус заявки>` кабинета: состояние дела и есть её статус.
_STATE_TONES: Final[dict[feedback_api.ComplaintState, str]] = {
    State.NEW: "new",
    State.IN_PROGRESS: "in_progress",
    State.RESOLVED: "done",
    State.CANCELLED: "cancelled",
}
SEVERITY_LABELS: Final[dict[feedback_api.ComplaintSeverity, str]] = {
    feedback_api.ComplaintSeverity.NORMAL: "Обычная",
    feedback_api.ComplaintSeverity.SERIOUS: "Серьёзная",
}
ANSWER_LABELS: Final[dict[feedback_api.ComplaintAnswer, str]] = {
    Answer.RESOLVED: "Да, всё хорошо",
    Answer.NOT_RESOLVED: "Нет, не решено",
    Answer.NO_ANSWER: "Гость не ответил",
}
SOURCE_LABELS: Final[dict[feedback_api.ComplaintSource, str]] = {
    Source.GUEST_CHAT: "Гость написал в чат",
    Source.QR_FORM: "Форма по QR",
    Source.RATING: "Плохая оценка заявки",
    Source.STAFF: "Записано со слов гостя",
}
NO_SERVICE_LABEL: Final = "Не ясно"
NO_PLACE: Final = "Место не указано"
RATING_WITHOUT_WORDS: Final = "Гость поставил заявке палец вниз и ничего не написал."
WORDS_ERASED: Final = "Слова гостя удалены: прошло {days} дней."
NO_CONTACT: Final = "Гость не оставил — ответить некуда"


async def require_reader(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля, если раздел есть и открыт сотруднику; иначе 404."""
    config = await queue.tenant_config(staff)
    if config is None or not rights.can_read(staff, config):
        raise HTTPException(status_code=404)
    return config


async def require_recording(staff: StaffContext) -> TenantConfig:
    config = await queue.tenant_config(staff)
    if config is None or not rights.recording_on(config):
        raise HTTPException(status_code=404)
    return config


def _endpoint(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/api/complaints"


def parse_page(raw: str | None) -> int:
    """Номер страницы из адреса; непонятный — первая (канон `queue_filters.parse_queue_tab`)."""
    if raw is None or not raw.isdecimal() or len(raw) > 4:
        return 1
    return max(int(raw), 1)


def tabs(tenant_slug: str, current: str) -> list[dict[str, Any]]:
    """«Открытые · Решённые · Отчёт» — одни на список и отчёт."""
    base = rights.list_path(tenant_slug)
    shown = (
        (TAB_OPEN, "Открытые", base),
        (TAB_CLOSED, "Решённые", f"{base}?tab=closed"),
        (TAB_REPORT, "Отчёт", rights.report_path(tenant_slug)),
    )
    return [{"title": title, "href": href, "active": key == current} for key, title, href in shown]


async def list_context(
    staff: StaffContext, config: TenantConfig, *, tab: str | None, page: int
) -> dict[str, Any]:
    """Контекст `complaints.html`: открытые или решённые дела, новые сверху."""
    is_open = tab != TAB_CLOSED
    found = await feedback_api.list_complaints(
        by=rights.reader(staff), is_open=is_open, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE
    )
    names = await service_names()
    now = utc_now()
    base = rights.list_path(staff.tenant_slug)

    def path(*, closed: bool, page_number: int = 1) -> str:
        query = ["tab=closed"] if closed else []
        if page_number > 1:
            query.append(f"page={page_number}")
        return f"{base}?{'&'.join(query)}" if query else base

    return {
        "tenant_name": staff.tenant_name,
        "tabs": tabs(staff.tenant_slug, TAB_OPEN if is_open else TAB_CLOSED),
        "is_open_tab": is_open,
        "rows": [_row(staff.tenant_slug, case, config, names, now) for case in found[:PAGE_SIZE]],
        "newer_href": path(closed=not is_open, page_number=page - 1) if page > 1 else None,
        "older_href": (
            path(closed=not is_open, page_number=page + 1) if len(found) > PAGE_SIZE else None
        ),
        "new_href": rights.new_path(staff.tenant_slug) if rights.recording_on(config) else None,
        "sheets_href": rights.sheets_path(staff.tenant_slug)
        if form_is_on(config.complaints)
        else None,
    }


def _row(
    tenant_slug: str,
    case: feedback_api.ComplaintRead,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    now: datetime,
) -> dict[str, Any]:
    words = " ".join((case.text or case.gist or _no_words(case, now)).split())
    if len(words) > PREVIEW_CHARS:
        words = words[: PREVIEW_CHARS - 1].rstrip() + "…"
    service = names.get(case.category_id) if case.category_id is not None else None
    meta = (where_label(case, config), feedback_api.COMPLAINT_CAUSE_LABELS[case.cause], service)
    return {
        "href": rights.case_path(tenant_slug, case.id),
        "number": case.number,
        "words": words,
        "meta": " · ".join(part for part in meta if part),
        "when": moment_label(case.created_at, config),
        "taken_by": case.taken_by,
        **_badges(case),
    }


def _badges(case: feedback_api.ComplaintRead) -> dict[str, Any]:
    is_open = case.closed_at is None
    return {
        "state_label": STATE_LABELS[case.state],
        "state_tone": _STATE_TONES[case.state],
        "is_serious": case.severity is feedback_api.ComplaintSeverity.SERIOUS,
        "wants_person": case.wants_person and is_open,
    }


async def new_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Контекст `complaint_new.html`. `reads` — сотрудник потом увидит дело; остальным форма
    говорит об этом до отправки."""
    categories = await requests_api.list_categories()
    return {
        "tenant_name": staff.tenant_name,
        "endpoint": _endpoint(staff.tenant_slug),
        "reads": rights.can_read(staff, config),
        "service_name": _complaints_service_name(categories, config),
        "back_href": (
            rights.list_path(staff.tenant_slug)
            if rights.can_read(staff, config)
            else f"/staff/{staff.tenant_slug}/requests"
        ),
        "text_max": feedback_api.COMPLAINT_TEXT_MAX_CHARS,
        "room_max": ROOM_NUMBER_MAX_LENGTH,
        "causes": _causes(),
        "default_cause": feedback_api.ComplaintCause.OTHER.value,
        "places": [{"key": p.key, "title": p.names.ru} for p in config.complaints.places],
        "services": _services(categories),
        "no_service": NO_SERVICE_LABEL,
    }


async def case_context(
    staff: StaffContext, config: TenantConfig, complaint_id: uuid.UUID
) -> dict[str, Any]:
    """Контекст `complaint.html`; нет дела или права — ERR-COMPLAINT-002 домена (404)."""
    case = await feedback_api.get_complaint(complaint_id, by=rights.reader(staff))
    categories = await requests_api.list_categories()
    names = {category.id: category.name for category in categories}
    path = rights.case_path(staff.tenant_slug, case.id)
    is_open = case.closed_at is None
    answered = case.guest_answer
    service = names.get(case.category_id) if case.category_id is not None else None
    return {
        "tenant_name": staff.tenant_name,
        "endpoint": f"{_endpoint(staff.tenant_slug)}/{case.id}",
        "number": case.number,
        **_badges(case),
        "is_open": is_open,
        "can_take": case.state is State.NEW,
        # Карточка не завелась (ERR-COMPLAINT-006): людей ещё не позвали.
        "card_missing": is_open and not case.card_created,
        "words": case.text,
        "no_words": None if case.text or case.gist else _no_words(case, utc_now()),
        "translation": case.translation_ru,
        "gist": case.gist if case.gist != case.text else None,
        "photos": [
            {"href": f"{path}/photos/{file_id}", "alt": f"Фото {index} к жалобе №{case.number}"}
            for index, file_id in enumerate(case.photo_file_ids, start=1)
        ],
        "where": where_label(case, config) or NO_PLACE,
        "facts": _facts(case, config),
        "conversation_href": (
            f"{path}/conversation"
            if case.conversation_id is not None and conversations.section_enabled()
            else None
        ),
        "cause": case.cause.value,
        "causes": _causes(),
        "category_id": str(case.category_id) if case.category_id is not None else "",
        "services": _services(categories),
        "no_service": NO_SERVICE_LABEL,
        "severity": case.severity.value,
        "severities": [
            {"key": key.value, "title": title} for key, title in SEVERITY_LABELS.items()
        ],
        "about": [
            ("Причина", feedback_api.COMPLAINT_CAUSE_LABELS[case.cause]),
            ("На какую службу", service or NO_SERVICE_LABEL),
            ("Тяжесть", SEVERITY_LABELS[case.severity]),
        ],
        "measures": case.measures or "",
        "outcome": case.outcome or "",
        "text_max": feedback_api.COMPLAINT_TEXT_MAX_CHARS,
        "requests": [
            _linked_request(request, names)
            for request in await requests_api.list_requests_by_ids(case.request_ids)
        ],
        "other_requests": [
            _linked_request(request, names)
            for request in await requests_api.list_requests_by_ids(await _other_requests(case))
        ],
        # Службу жалоб не предлагаем: дело и так у неё, чинит другая.
        "request_services": _services(
            c for c in categories if c.key != config.complaints.service_key
        ),
        "request_max": SUMMARY_MAX_LENGTH,
        "guest_answer": ANSWER_LABELS[answered] if answered is not None else None,
        "asked_in_chat": case.source is Source.GUEST_CHAT,
        # Ответ вносит сотрудник, пока гость не ответил сам; «не ответил» поменять можно.
        "answers": (
            [
                {"key": key.value, "title": title, "reopens": key is Answer.NOT_RESOLVED}
                for key, title in ANSWER_LABELS.items()
                if key is not answered
            ]
            if case.state is State.RESOLVED and answered in (None, Answer.NO_ANSWER)
            else []
        ),
    }


async def _other_requests(case: feedback_api.ComplaintRead) -> list[uuid.UUID]:
    """Заявки того же диалога, которых к делу не привязали: «принесите полотенца» — не починка
    кондиционера, но ответственный должен знать, что гость уже просил (spec 0119 §5)."""
    if case.conversation_id is None:
        return []
    linked = set(case.request_ids)
    return [
        request_id
        for request_id in await load_conversation_request_ids(case.conversation_id)
        if request_id not in linked
    ]


def _facts(case: feedback_api.ComplaintRead, config: TenantConfig) -> list[tuple[str, str]]:
    """«Когда», «Откуда», «Ведёт», «Закрыли» — только известное; место — в шапке дела."""
    source = SOURCE_LABELS[case.source]
    if case.created_by_display_name:
        source = f"{source}: {case.created_by_display_name}"
    facts: list[tuple[str, str | None]] = [
        ("Когда", moment_label(case.created_at, config)),
        ("Откуда", source),
        ("Как связаться", _contact(case)),
        ("Ведёт", case.taken_by),
        ("Взяли", moment_label(case.taken_at, config) if case.taken_at else None),
        ("Закрыли", moment_label(case.closed_at, config) if case.closed_at else None),
        ("Кто закрыл", case.closed_by),
    ]
    return [(label, value) for label, value in facts if value]


def _contact(case: feedback_api.ComplaintRead) -> str | None:
    """Контакт спрашивает только форма по QR; пусто — гость пропустил вопрос либо вышел срок."""
    if case.source is not Source.QR_FORM or case.contact is not None:
        return case.contact
    return None if _is_expired(case, utc_now()) else NO_CONTACT


def where_label(
    case: feedback_api.ComplaintRead | feedback_api.ComplaintRef, config: TenantConfig
) -> str | None:
    """«Комната 305», «Лифт»; номер из формы по QR никто не проверял — так и сказано."""
    parts = []
    if case.room_number:
        unconfirmed = case.source is Source.QR_FORM and not case.room_confirmed
        parts.append(
            f"Комната {case.room_number}" + (" (номер не подтверждён)" if unconfirmed else "")
        )
    place = place_title(case, config)
    if place:
        parts.append(place)
    return ", ".join(parts) or None


def place_title(
    case: feedback_api.ComplaintRead | feedback_api.ComplaintRef, config: TenantConfig | None
) -> str | None:
    """«Лифт» — место из настройки отеля; место из неё убрали — его ключ."""
    if case.place_key is None:
        return None
    places = config.complaints.places if config is not None else ()
    return next((p.names.ru for p in places if p.key == case.place_key), case.place_key)


def _no_words(case: feedback_api.ComplaintRead, now: datetime) -> str:
    if case.source is Source.RATING and not _is_expired(case, now):
        return RATING_WITHOUT_WORDS
    return WORDS_ERASED.format(days=get_settings().messages_retention_days)


def _is_expired(case: feedback_api.ComplaintRead, now: datetime) -> bool:
    """Срок слов и контакта гостя вышел (spec 0032): пусто — потому что стёрто."""
    return now - case.created_at >= timedelta(days=get_settings().messages_retention_days)


def moment_label(moment: datetime, config: TenantConfig) -> str:
    return moment.astimezone(config.tzinfo).strftime("%d.%m.%Y %H:%M")


def _linked_request(
    request: requests_api.ServiceRequestRead, names: dict[uuid.UUID, str]
) -> dict[str, Any]:
    number = f"#{request.daily_number}" if request.daily_number is not None else None
    parts = (number, names.get(request.category_id))
    return {
        "summary": request.summary,
        "meta": " · ".join(part for part in parts if part),
        "state_label": queue.STATUS_LABELS[request.status],
        "state_tone": request.status.value,
    }


def _causes() -> list[dict[str, str]]:
    return [
        {"key": key.value, "title": title}
        for key, title in feedback_api.COMPLAINT_CAUSE_LABELS.items()
    ]


def _services(categories: Iterable[requests_api.RequestCategoryRead]) -> list[dict[str, str]]:
    return [{"id": str(category.id), "name": category.name} for category in categories]


async def service_names() -> dict[uuid.UUID, str]:
    return {category.id: category.name for category in await requests_api.list_categories()}


def _complaints_service_name(
    categories: list[requests_api.RequestCategoryRead], config: TenantConfig
) -> str | None:
    key = config.complaints.service_key
    return next((category.name for category in categories if category.key == key), None)
