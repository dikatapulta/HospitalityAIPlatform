"""Данные страницы «Журнал изменений» (spec 0041 §2.4, §4; issue #370).

Читает журнал ядра (`platform.staff_actions`) за один день отеля и
раскладывает строки по колонкам «Время · Сотрудник · Действие · Что».
Подписи действий и формат «Что» живут здесь: журнал хранит значения и
снапшоты, слова для менеджера — забота страницы.

Старший службы видит строки своих служб (spec 0045 §3): служба «откуда» или
«куда» — одна из его служб, срез — в SQL журнала (`category_ids`), граница —
`scope`, та же, что у очереди. Строк заселения у него нет, как и пунктов
фильтра о них; логины фильтра — только из строк его служб.

Строки о сотруднике (sec#44: должность, этап подписи, сброс подписи, уровень и службы,
согласия на ИИ) называют его по нынешнему имени учётки — одним чтением состава отеля на
страницу; стёртой учётки в составе нет, и вместо имени — «—».

Фильтры — GET-форма без JS: день (по поясу отеля, по умолчанию сегодня),
сотрудник (логины из самого журнала), действие. Непонятное значение фильтра
не даёт 422, а сбрасывается к умолчанию (канон `summary.parse_summary_day`):
ссылку с опечаткой мог прислать коллега.

Над журналом — семь дней ссылками (#1684): число записей у дня — с теми же
фильтрами, одним запросом по индексу журнала (`count_staff_actions`). Строки —
по часам: `<tbody>` на час, граница часа — толще (`changes.css`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from itertools import groupby
from typing import Any, Final
from urllib.parse import urlencode

from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_actions, staff_team
from hospitality.platform.models import AiRecipient, StaffRole
from hospitality.platform.staff_actions import AUTOMATIC_ACTIONS, StaffAction, StaffActionRead
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import month_day_ru, plural
from hospitality.staff_portal import ai_consent, checkin, scope, team

# Страница журнала — 200 строк, дальше «Показать более ранние» (§2.4).
PAGE_SIZE: Final = 200
# Полоса дней над журналом (#1684): семь дней, у сегодняшнего вместо дня недели — «сегодня».
STRIP_DAYS: Final = 7
_WEEKDAYS: Final = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_TODAY_LABEL: Final = "сегодня"

# Подписи действий (§2.2) — порядок словаря задаёт порядок пунктов фильтра.
# Род не нужен: по логину не видно, кто сотрудник (§4).
ACTION_LABELS: Final[dict[StaffAction, str]] = {
    StaffAction.REQUEST_CREATED: "Создана вручную",
    StaffAction.REQUEST_CLAIMED: "Взята в работу",
    StaffAction.REQUEST_DONE: "Выполнена",
    StaffAction.REQUEST_REOPENED: "Возвращена в работу",
    StaffAction.REQUEST_CANCELLED: "Отменена",
    StaffAction.REQUEST_RETURNED: "Возвращена в очередь",
    StaffAction.REQUEST_TRANSFERRED: "Передана в другую службу",
    StaffAction.REQUEST_DIRECTED: "Направлена горничной",
    StaffAction.REQUEST_PAYMENT_MARKED: "Оплачено",
    StaffAction.REQUEST_PAID_ONLINE: "Оплачено онлайн",
    StaffAction.TABLE_BOOKING_ANSWERED: "Ответ на бронь столика",
    StaffAction.COMPLAINT_SEVERITY_CHANGED: "Изменена тяжесть жалобы",
    StaffAction.PREARRIVAL_DOCUMENT_SHOWN: "Показаны данные документа",
    StaffAction.STAY_CHECKED_IN: "Заселение",
    StaffAction.STAY_CHECKED_OUT: "Выезд",
    StaffAction.STAY_MOVED: "Переселение",
    StaffAction.STAY_EXTENDED: "Продление",
    StaffAction.STAY_CHECKOUT_TIME_CHANGED: "Время выезда",
    StaffAction.STAY_CODE_REISSUED: "Новый код",
    StaffAction.STAY_AUTO_CHECKED_OUT: "Выезд по сроку",
    StaffAction.STAY_PMS_CHECKED_IN: "Заселение из Opera",
    StaffAction.STAY_PMS_LINKED: "Связано с Opera",
    StaffAction.STAY_PMS_MOVED: "Переселение из Opera",
    StaffAction.STAY_PMS_EXTENDED: "Срок из Opera",
    StaffAction.STAY_PMS_CHECKED_OUT: "Выезд из Opera",
    StaffAction.ACT_REQUISITES_EDITED: "Реквизиты исправлены",
    StaffAction.ACT_REQUISITES_CHECKED: "Реквизиты проверены",
    StaffAction.WORK_COMPLETION_ACT_CREATED: "АВР сформирован",
    StaffAction.SHOWROOM_SCENE_REPLACED: "Сцена 3D-витрины обновлена",
    StaffAction.MANAGER_INVITE_ISSUED: "Приглашение менеджера",
    StaffAction.MEMBER_MADE_MANAGER: "Назначен менеджер",
    StaffAction.MANAGER_ROLE_REMOVED: "Снят менеджер",
    StaffAction.MEMBER_PASSWORD_RESET_ISSUED: "Выдана ссылка нового пароля",
    StaffAction.MEMBER_DEACTIVATED: "Отключён сотрудник",
    StaffAction.MEMO_ARCHIVE_KEEPER_SET: "Назначен хранитель архива записок",
    StaffAction.MEMO_ARCHIVE_KEEPER_REMOVED: "Снят хранитель архива записок",
    StaffAction.MEMO_ARCHIVE_SUPERADMIN_EXPORT: "Суперадмин скачал записки из архива",
    StaffAction.TIMESHEET_ACCESS_SET: "Выдан доступ к табелю",
    StaffAction.TIMESHEET_ACCESS_REMOVED: "Снят доступ к табелю",
    StaffAction.BUDGET_ACCESS_SET: "Выдан доступ к бюджетам",
    StaffAction.BUDGET_ACCESS_REMOVED: "Снят доступ к бюджетам",
    StaffAction.MEMBER_RENAMED: "Изменено имя",
    StaffAction.MEMBER_JOB_TITLE_CHANGED: "Изменена должность",
    StaffAction.MEMBER_MEMO_STAGE_CHANGED: "Изменён этап подписи",
    StaffAction.MEMBER_SIGNATURE_RESET: "Сброшена подпись",
    StaffAction.SEAT_INVITE_ISSUED: "Приглашение с этапом или должностью",
    StaffAction.SEAT_INVITE_REISSUED: "Новая ссылка приглашения с этапом или должностью",
    StaffAction.MEMO_DEPOSIT_TEMPLATE_SAVED: "Изменён шаблон «Возврат депозита»",
    StaffAction.MEMO_ROUTES_SAVED: "Изменены порядки подписи записок",
    StaffAction.MEMO_APPROVERS_SAVED: "Изменено, кто утверждает записки",
    StaffAction.MEMBER_ACCESS_CHANGED: "Изменены уровень и службы",
    StaffAction.MEMBER_AI_CONSENTS_CHANGED: "Изменены согласия на ИИ",
    StaffAction.STAFF_INVITE_ISSUED: "Приглашение сотрудника",
    StaffAction.STAFF_INVITE_REISSUED: "Новая ссылка приглашения сотрудника",
    StaffAction.INVITE_REVOKED: "Отозвано приглашение",
    StaffAction.MEMO_TEMPLATES_SAVED: "Изменены шаблоны записок",
    StaffAction.MEMO_LOGO_CHANGED: "Изменён логотип для печати",
    StaffAction.CABINET_MARK_CHANGED: "Изменён знак кабинета или подпись иконки",
    StaffAction.CABINET_PHONE_BACKGROUND_CHANGED: "Изменён фон кабинета на телефоне",
    # Журнал выгрузок «Продаж» (spec 0108 §3): что и сколько строк, без содержимого.
    StaffAction.SALES_EXPORT_GUESTS: "Выгружен список гостей",
    StaffAction.SALES_EXPORT_CLIENTS: "Выгружены клиенты и контакты",
    StaffAction.SALES_EXPORT_ATTACHMENT: "Скачано вложение",
    StaffAction.SALES_EXPORT_FINANCE: "Выгружен обзор с суммами",
    StaffAction.REVIEWS_ACCESS_SET: "Выдан доступ к ответам на отзывы",
    StaffAction.REVIEWS_ACCESS_REMOVED: "Снят доступ к ответам на отзывы",
    StaffAction.REVIEW_SETTINGS_SAVED: "Изменены настройки ответов на отзывы",
}
# Строки о сотруднике, где «Что» — только его имя: сброс подписи, доступ к ответам на отзывы.
_WHOSE_ONLY_ACTIONS: Final = frozenset(
    {
        StaffAction.MEMBER_SIGNATURE_RESET,
        StaffAction.REVIEWS_ACCESS_SET,
        StaffAction.REVIEWS_ACCESS_REMOVED,
    }
)
# Строки о сотруднике (sec#44): «Что» — его имя, у остальных — ещё было → стало.
_MEMBER_ACTIONS: Final = frozenset(
    {
        StaffAction.MEMBER_JOB_TITLE_CHANGED,
        StaffAction.MEMBER_MEMO_STAGE_CHANGED,
        StaffAction.MEMBER_ACCESS_CHANGED,
        StaffAction.MEMBER_AI_CONSENTS_CHANGED,
        StaffAction.MEMO_ROUTES_SAVED,
        *_WHOSE_ONLY_ACTIONS,
    }
)
# Действия с заявкой (и с запросом АВР — он тоже заявка) — пункты фильтра у
# старшего: строк заселения он не видит.
_REQUEST_ACTIONS: Final = frozenset(
    {
        StaffAction.REQUEST_CREATED,
        StaffAction.REQUEST_CLAIMED,
        StaffAction.REQUEST_DONE,
        StaffAction.REQUEST_REOPENED,
        StaffAction.REQUEST_CANCELLED,
        StaffAction.REQUEST_RETURNED,
        StaffAction.REQUEST_TRANSFERRED,
        StaffAction.REQUEST_DIRECTED,
        StaffAction.REQUEST_PAYMENT_MARKED,
        StaffAction.REQUEST_PAID_ONLINE,
        StaffAction.TABLE_BOOKING_ANSWERED,
        StaffAction.COMPLAINT_SEVERITY_CHANGED,
        StaffAction.ACT_REQUISITES_EDITED,
        StaffAction.ACT_REQUISITES_CHECKED,
        StaffAction.WORK_COMPLETION_ACT_CREATED,
    }
)
_DONE_WITH_NOTE_LABEL: Final = "Выполнена с оговоркой"
_NO_LOGIN_LABEL: Final = "без логина"
# Колонка «Сотрудник» у действия системы (spec 0043 §2.3): не «без логина» —
# это не учётка без логина, а отсутствие человека.
_AUTOMATIC_LABEL: Final = "автоматически"

# Границы правдоподобного дня и сдвига: дальше — не опечатка, а мусор, и
# `date.max` + сутки или сдвиг вне bigint дали бы 500 вместо страницы.
_MIN_YEAR: Final = 2000
_MAX_YEAR: Final = 2100
_MAX_OFFSET: Final = 1_000_000


@dataclass(frozen=True)
class ChangesFilters:
    """Разобранные фильтры запроса: день отеля, логин, действие, сдвиг."""

    day: date
    login: str | None
    action: StaffAction | None
    offset: int


def parse_filters(query: dict[str, str], *, today: date) -> ChangesFilters:
    """Фильтры из query-параметров; всё непонятное — умолчание, не 422."""
    try:
        day = date.fromisoformat(query.get("day", ""))
    except ValueError:
        day = today
    if not _MIN_YEAR <= day.year <= _MAX_YEAR:
        day = today
    try:
        action: StaffAction | None = StaffAction(query.get("action", ""))
    except ValueError:
        action = None
    raw_offset = query.get("offset", "")
    offset = min(int(raw_offset), _MAX_OFFSET) if raw_offset.isdecimal() else 0
    return ChangesFilters(day=day, login=query.get("login") or None, action=action, offset=offset)


def day_window_utc(day: date, zone: tzinfo) -> tuple[datetime, datetime]:
    """Сутки отеля как полуинтервал UTC `[00:00, 24:00)` по его поясу (§2.4)."""
    start = datetime.combine(day, time(0), tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


async def build_changes_context(staff: StaffContext, query: dict[str, str]) -> dict[str, Any]:
    """Контекст шаблона `changes.html`.

    Вызывается внутри контекста тенанта запроса — журнал читается под RLS,
    чужих строк на странице не окажется (P-4). Строк берётся на одну больше
    страницы: лишняя говорит, что есть «более ранние».
    """
    zone = await checkin.hotel_zone(staff)
    today = utc_now().astimezone(zone).date()
    filters = parse_filters(query, today=today)
    day_start, day_end = day_window_utc(filters.day, zone)
    categories = await requests_api.list_categories()
    category_ids = scope.allowed_category_ids(staff, categories)
    actions = frozenset({filters.action}) if filters.action is not None else None
    rows = await staff_actions.list_staff_actions(
        day_start=day_start,
        day_end=day_end,
        actor_login=filters.login,
        actions=actions,
        limit=PAGE_SIZE + 1,
        offset=filters.offset,
        category_ids=category_ids,
    )
    days = strip_days(filters.day, today)
    counts = await staff_actions.count_staff_actions(
        windows=[day_window_utc(day, zone) for day in days],
        actor_login=filters.login,
        actions=actions,
        category_ids=category_ids,
    )
    logins = await staff_actions.list_staff_action_logins(category_ids=category_ids)
    has_more = len(rows) > PAGE_SIZE
    names = await _member_names(staff, rows[:PAGE_SIZE])
    shown = [_row(row, zone, filters.day, names) for row in rows[:PAGE_SIZE]]
    total = counts[days.index(filters.day)]
    return {
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "retention_days": get_settings().messages_retention_days,
        "own_services": scope.own_services_label(staff, categories),
        "day_value": filters.day.isoformat(),
        "login_options": logins,
        "selected_login": filters.login or "",
        "action_options": [
            {"value": action.value, "label": label}
            for action, label in ACTION_LABELS.items()
            if category_ids is None or action in _REQUEST_ACTIONS
        ],
        "selected_action": filters.action.value if filters.action is not None else "",
        "days": [
            _strip_day(staff.tenant_slug, filters, day, today, count)
            for day, count in zip(days, counts, strict=True)
        ],
        "total_label": f"{total} {plural(total, 'запись', 'записи', 'записей')}",
        "hours": [list(group) for _, group in groupby(shown, key=lambda row: row["time"][:2])],
        "earlier_href": (
            _changes_href(staff.tenant_slug, filters, filters.day, filters.offset + PAGE_SIZE)
            if has_more
            else None
        ),
    }


def strip_days(selected: date, today: date) -> list[date]:
    """Семь дней полосы (#1684), по порядку: последняя неделя отеля, если выбранный день
    в ней, — полоса не сдвигается от нажатия на её день; иначе выбранный посередине
    (день из будущего — последним)."""
    if today - timedelta(days=STRIP_DAYS - 1) <= selected <= today:
        last = today
    elif selected < today:
        last = selected + timedelta(days=STRIP_DAYS // 2)
    else:
        last = selected
    return [last - timedelta(days=back) for back in range(STRIP_DAYS - 1, -1, -1)]


def _strip_day(
    tenant_slug: str, filters: ChangesFilters, day: date, today: date, count: int
) -> dict[str, Any]:
    """Плашка дня: ссылка с теми же фильтрами, с первой страницы. `current` — `page` у
    выбранного дня, `date` у сегодняшнего (aria-current: читалка называет его «текущая дата»)."""
    current = "page" if day == filters.day else "date" if day == today else None
    return {
        "href": _changes_href(tenant_slug, filters, day, 0),
        "weekday": _WEEKDAYS[day.weekday()],
        "today_label": _TODAY_LABEL if day == today else None,
        "number": day.day,
        "date_label": month_day_ru(day),
        "count": count,
        "current": current,
    }


async def access_label() -> staff_team.AccessLabel:
    """«Было → стало» строки «Изменены уровень и службы» (sec#44): «Старший службы (Ресепшен,
    Уборка)» — названия служб отеля на момент смены, снимком. Зовёт HTTP-действие в контексте
    отеля; ядро названий уровней и служб не знает."""
    names = {category.key: category.name for category in await requests_api.list_categories()}

    def label(role: StaffRole, service_keys: Sequence[str]) -> str:
        services = ", ".join(names.get(key, key) for key in service_keys)
        return f"{team.role_label(role)} ({services})" if services else team.role_label(role)

    return label


def consents_label(recipients: Sequence[str]) -> str:
    """«Было → стало» строки «Изменены согласия на ИИ» (sec#44) — подписями галочек
    «Сотрудников», в их порядке: «Наставник — OpenAI, Помощник — Anthropic»; пусто — «нет»."""
    chips = [
        ai_consent.RECIPIENT_CHIPS[recipient]
        for recipient in AiRecipient
        if recipient.value in recipients
    ]
    return ", ".join(chips) or "нет"


async def _member_names(staff: StaffContext, rows: list[StaffActionRead]) -> dict[uuid.UUID, str]:
    """Имена учёток из строк о сотруднике; таких строк нет — состав не читается."""
    if not any(row.action in _MEMBER_ACTIONS for row in rows):
        return {}
    members = await staff_team.list_tenant_members(staff.tenant_id)
    return {member.user_id: member.display_name for member in members}


def _row(
    row: StaffActionRead, zone: tzinfo, day: date, names: Mapping[uuid.UUID, str]
) -> dict[str, str]:
    return {
        "time": row.occurred_at.astimezone(zone).strftime("%H:%M"),
        "login": (
            _AUTOMATIC_LABEL
            if row.action in AUTOMATIC_ACTIONS
            else row.actor_login or _NO_LOGIN_LABEL
        ),
        "action": action_label(row),
        "subject": subject_label(row, day, names=names),
    }


def action_label(row: StaffActionRead) -> str:
    """Подпись действия; «Выполнена» с примечанием — «с оговоркой» (§2.2)."""
    if row.action is StaffAction.REQUEST_DONE and row.with_note:
        return _DONE_WITH_NOTE_LABEL
    return ACTION_LABELS[row.action]


def subject_label(
    row: StaffActionRead, day: date, *, names: Mapping[uuid.UUID, str] | None = None
) -> str:
    """Колонка «Что» (§2.2): заявка — `#12 · Уборка · 305`, Stay — комната, смена
    имени учётки — `было → стало` (#1335), должности, этапа подписи, уровня и служб,
    согласий на ИИ, места в порядках записок — `Имя: было → стало`, сброс подписи —
    `Имя` (sec#44; имя — из `names`, нынешнее).

    У передачи служба — «откуда → куда» (`#12 · Уборка → Инженер · 305`,
    spec 0042 §2.3), по образцу переселения.

    Заявка не из выбранного дня показывается с датой — `#12 (15.10)`: номер
    уникален только внутри дня, и вчерашнюю `#12` не отличить от сегодняшней.
    """
    if row.request_id is not None:
        number = f"#{row.request_daily_number}" if row.request_daily_number else "#?"
        if row.request_service_day is not None and row.request_service_day != day:
            number += f" ({row.request_service_day.strftime('%d.%m')})"
        service = row.category_name
        if row.action is StaffAction.REQUEST_TRANSFERRED:
            service = f"{row.category_name or '—'} → {row.category_name_to or '—'}"
        parts = [number, service, row.room_number]
        return " · ".join(part for part in parts if part)
    if row.action is StaffAction.MEMBER_RENAMED:
        # Имена обезличены по обращению уволенного (subject-requests-staff §7) — «—».
        return f"{row.subject_name or '—'} → {row.subject_name_to or '—'}"
    if row.action is StaffAction.MEMO_ROUTES_SAVED and row.subject_name is None:
        # Правка без людей (spec 0117 §3): что изменилось; строки до #1917 — «—».
        return row.subject_name_to or "—"
    if row.action in _MEMBER_ACTIONS:
        whose = (names or {}).get(row.subject_user_id, "—") if row.subject_user_id else "—"
        if row.action in _WHOSE_ONLY_ACTIONS:
            return whose
        return f"{whose}: {row.subject_name or '—'} → {row.subject_name_to or '—'}"
    if row.rows_count is not None:
        return f"строк: {row.rows_count}"  # выгрузка «Продаж» (spec 0108 §3)
    if row.booking_ref is not None:
        return f"бронь {row.booking_ref}"  # анкета до заезда (spec 0104 §5)
    room = row.room_number or "—"
    if row.action in (StaffAction.STAY_MOVED, StaffAction.STAY_PMS_MOVED):
        return f"{room} → {row.room_number_to or '—'}"
    if row.action is StaffAction.STAY_EXTENDED and row.nights:
        return f"{room} · на {row.nights} {nights_word(row.nights)}"
    return room


def nights_word(count: int) -> str:
    """«ночь / ночи / ночей» по числу: 1 ночь, 2 ночи, 5 ночей, 21 ночь."""
    if count % 10 == 1 and count % 100 != 11:
        return "ночь"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "ночи"
    return "ночей"


def _changes_href(tenant_slug: str, filters: ChangesFilters, day: date, offset: int) -> str:
    """Ссылка журнала с теми же фильтрами: плашка дня (сдвиг 0) и «Показать более ранние»."""
    params = {"day": day.isoformat()}
    if offset:
        params["offset"] = str(offset)
    if filters.login:
        params["login"] = filters.login
    if filters.action is not None:
        params["action"] = filters.action.value
    return f"/staff/{tenant_slug}/changes?{urlencode(params)}"
