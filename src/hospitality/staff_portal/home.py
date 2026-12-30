"""Данные главной кабинета v3 (issue #635, PR 2; макет основателя 02.11, до него
— staff-dashboard-v2, #462): приветствие со строкой-итогом, карточки с живыми
числами, «Требует внимания» вкладками, быстрые действия и «К передаче смены».

Числа считают не здесь, а владельцы данных через свои `api.py` (P-5, R-5):
открытые заявки — `requests_api.list_open_requests` (тот же срез по службам
сотрудника и потолок, что у ленты очереди, spec 0045 §5), просрочка —
`queue.is_overdue` и «долго в работе» — `queue.is_stalled` (одно правило с
карточкой очереди и сигналом кабинета, P-12), заезды и выезды — `guests_api.list_active_stays`,
выезды и уборка — срезы самой доски (`turnovers.board_counts`). Карточки, полосу уборки
и кольцо ожидания раскладывает `home_cards.py` (#1683); здесь — что кому показать.

«Просрочено» — только невзятые сверх срока отеля, как метка «просрочена» в
очереди; «долго в работе» видно меткой строки, но в это число не идёт. Отель
без срока ответа (напоминания выключены или конфига нет) просрочки не имеет
по определению: метки «Просрочено», вкладки «Просроченные» и дуги у кольца ожидания
у него нет — ноль читался бы как «сроки соблюдены».

Невзятая срочная — раньше всего (#1223): срок о ней не знает, а ЧП ждать срока не
может. Она меняет строку-итог на красную, открывает вкладку «Новые» (в ней все
невзятые, просроченные тоже) и стоит первой строкой; взятая — обычная строка.

Видимость — та же мини-матрица docs/RBAC.md, что у бокового меню: карточки и
быстрые действия берутся из `shell.nav_items` (P-12). Карточка числа есть только
у того, кому открыт её раздел: горничной незачем считать заселения, и её
страница не читает Stay вовсе. Очередь вне набора отеля (spec 0087) — главная без
заявок: карточки открытых разделов и их список (`_without_queue`), заявки не читаются.

Отель без конфига (онбординг не завершён) открывает главную без ошибки:
часы и день — по UTC (канон `checkin.hotel_zone`), но приветствие без времени
суток и без даты — UTC-утро у отеля в Алматы было бы враньём.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import month_day_ru, plural
from hospitality.staff_portal import (
    budgets,
    complaint_cards,
    floors,
    guest_reminders,
    home_cards,
    queue,
    queue_filters,
    scope,
    shell,
    welcome,
    welcome_manage,
)

# Потолок среза открытых заявок — тот же, что у ленты очереди: число на карточке
# обязано совпадать с тем, что сотрудник увидит, открыв очередь.
_OPEN_REQUESTS_LIMIT: Final = 200
# Строк во вкладке «Требует внимания» — срочные и дольше всех ждущие, не вся очередь:
# остальное — ссылкой «Ещё N — в очереди».
ATTENTION_ROWS: Final = 8

_WEEKDAYS: Final = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

# Быстрые действия — разделы меню без своих карточек (их и так видно выше).
_QUICK_KEYS: Final = (
    "floors",
    "handover",
    "catalog",
    "act_requests",
    "mentor",
    "welcome",
    "mentor_link",
    "codex_link",
    "model_3d_link",
    "summary",
    "knowledge",
    "changes",
    "stats",
    "team",
)

# Плашка менеджеру: у отеля не выбрана служба эскалаций (#786, spec 0039 §2.3) —
# гость, которому нужен человек, виден только в Telegram. Текст — показ основателю
# до кода, docs/founder-review/.
ESCALATION_NOTICE_TITLE: Final = "Не выбрана служба для гостей, которым нужен человек."
ESCALATION_NOTICE_TEXT: Final = (
    "Такие обращения не попадут в кабинет — только в Telegram. "
    "Обратитесь к администратору платформы."
)

# Вкладки «Требует внимания»: ключ, надпись, текст пустой вкладки.
_TABS: Final = (
    ("late", "Просроченные", "Просроченных заявок нет"),
    ("new", "Новые", "Новых заявок нет"),
    ("progress", "В работе", "Заявок в работе нет"),
    ("all", "Все", "Открытых заявок нет"),
)


def greeting(local_hour: int | None) -> str:
    """Приветствие по местному часу отеля; без часа (нет конфига) — нейтральное."""
    if local_hour is None:
        return "Здравствуйте"
    if 5 <= local_hour < 12:
        return "Доброе утро"
    if 12 <= local_hour < 18:
        return "Добрый день"
    if 18 <= local_hour < 23:
        return "Добрый вечер"
    return "Доброй ночи"


def date_label(day: date) -> str:
    """«Понедельник, 19 октября» — без локали процесса (её в контейнере нет)."""
    return f"{_WEEKDAYS[day.weekday()]}, {month_day_ru(day)}"


# Окончания отчества: второе слово с ними — «Имя Отчество», а не «Фамилия Имя» (#1877).
_PATRONYMIC_ENDINGS: Final = ("вич", "вна", "ична", "ұлы", "улы", "қызы", "кызы", "оглы")


def first_name(display_name: str) -> str:
    """Имя для приветствия: отель пишет «Фамилия Имя [Отчество]» (#1877).

    «Иванова Анна» → «Анна»; одно слово — оно само; второе слово — отчество
    («Анна Петровна») — первое. Пустое имя — пустая строка."""
    words = display_name.split()
    if len(words) < 2:
        return words[0] if words else ""
    if words[1].lower().endswith(_PATRONYMIC_ENDINGS):
        return words[0]
    return words[1]


def _requests_word(count: int) -> str:
    return plural(count, "заявка", "заявки", "заявок")


async def build_home_context(staff: StaffContext) -> dict[str, Any]:
    """Контекст шаблона `home.html`.

    Вызывается внутри контекста тенанта запроса (звено TenantResolver) —
    `requests_api` и `guests_api` читают под RLS текущего тенанта.
    """
    config = await queue.tenant_config(staff)
    now = utc_now()
    local_now = now.astimezone(config.tzinfo) if config is not None else now.astimezone(UTC)
    nav = {
        item["key"]: item
        for item in shell.nav_items(staff, config, budgets=await budgets.nav_open(staff, config))
    }

    if "requests" not in nav:
        return await _without_queue(staff, config, local_now, nav)

    hero = await _hero(staff, config, local_now, nav)
    # Категории нужны раньше заявок, только если очередь режется по службам.
    categories = None if staff.sees_all_services else await requests_api.list_categories()
    allowed = None if categories is None else scope.allowed_category_ids(staff, categories)
    requests = await requests_api.list_open_requests(
        limit=_OPEN_REQUESTS_LIMIT,
        category_ids=allowed,
        # Горничной — заявки уборки своих этажей, как в очереди (spec 0053 §2).
        floor_scope=(
            None if categories is None else await floors.floor_scope_for(staff, config, categories)
        ),
    )
    if requests and categories is None:
        categories = await requests_api.list_categories()
    keys = {category.id: category.key for category in categories or ()}
    names = {category.id: category.name for category in categories or ()}
    overdue_ids = {
        r.id for r in requests if queue.is_overdue(r, keys.get(r.category_id), config, now)
    }
    stalled_ids = {
        r.id for r in requests if queue.is_stalled(r, keys.get(r.category_id), config, now)
    }
    # Поднятые напоминаниями гостя (spec 0070 §5) — красной строкой, как просроченные.
    raised_ids = {
        r.id
        for r in requests
        if guest_reminders.is_guest_raised(r, keys.get(r.category_id), config)
    }
    # Срок ответа у отеля задан хотя бы для одной службы — просрочка бывает.
    tracked = config is not None and config.min_reminder_delay() is not None
    new_count = sum(1 for r in requests if r.status is requests_api.RequestStatus.NEW)
    no_services = scope.has_no_services(staff)

    oldest_late = min(
        (r for r in requests if r.id in overdue_ids), key=lambda r: r.created_at, default=None
    )
    urgent = [r for r in requests if _is_urgent_unclaimed(r)]

    queue_href = nav["requests"]["href"]
    tabs, rows = _attention(
        requests,
        overdue_ids=overdue_ids,
        stalled_ids=stalled_ids,
        raised_ids=raised_ids,
        tracked=tracked,
        names=names,
        deadlines=_deadlines(requests, keys, config),
        complaints=await complaint_cards.load_lines(
            staff, requests, late_ids=overdue_ids, service_names=names
        ),
        now=now,
        tenant_slug=staff.tenant_slug,
    )
    summary = (
        _urgent_summary(urgent, now)
        if urgent
        else _summary(tracked, len(overdue_ids), len(requests))
    )
    return hero | {
        "summary": None if no_services else summary,
        "new_request_href": f"{queue_href}/new",
        "requests_card": home_cards.requests_card(
            open_count=len(requests),
            new_count=new_count,
            late_count=len(overdue_ids) if tracked else None,
            oldest_late=oldest_late,
            urgent_count=len(urgent),
            now=now,
        ),
        **await _section_cards(nav, config, local_now),
        "tabs": tabs,
        "active_tab": (
            "new" if urgent else next((tab["key"] for tab in tabs if tab["count"]), "all")
        ),
        "has_urgent": bool(urgent),
        "rows": rows,
        "no_services_text": scope.NO_SERVICES_TEXT if no_services else None,
        "queue_href": queue_href,
        "quick_title": "Быстрые действия",
        "claim_endpoint": f"/staff/{staff.tenant_slug}/api/requests",
        "quick_actions": [
            {"title": "Новая заявка", "href": f"{queue_href}/new", "icon": "plus", "accent": True},
            *(nav[key] for key in _QUICK_KEYS if key in nav),
        ],
        "handover_numbers": (
            {
                "open": len(requests),
                "late": len(overdue_ids) if tracked else None,
                "free": new_count,
            }
            if "handover" in nav
            else None
        ),
    }


async def _hero(
    staff: StaffContext,
    config: TenantConfig | None,
    local_now: datetime,
    nav: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Шапка главной — одна с очередью в наборе отеля и без неё; под ней первой карточкой —
    непройденный Welcome-тренинг (spec 0118 §5), а старшему и менеджеру — дела новичков, ждущие
    подтверждения (§13)."""
    return {
        "tenant_name": staff.tenant_name,
        "greeting": greeting(local_now.hour if config is not None else None),
        "first_name": first_name(staff.display_name),
        "date_label": date_label(local_now.date()) if config is not None else None,
        "escalation_notice": _escalation_notice(staff, config),
        "welcome_card": await welcome.home_card(staff, config),
        "welcome_waiting": await welcome_manage.home_line(staff, config),
        "handover_href": nav["handover"]["href"] if "handover" in nav else None,
    }


async def _section_cards(
    nav: dict[str, dict[str, Any]], config: TenantConfig | None, local_now: datetime
) -> dict[str, Any]:
    """Карточки разделов кроме очереди — только открытых сотруднику, иначе None."""
    return {
        "day_card": (
            await home_cards.day_card(nav["checkin"]["href"], local_now)
            if "checkin" in nav
            else None
        ),
        "cleaning_card": (
            await home_cards.cleaning_card(nav["turnovers"]["href"], config)
            if "turnovers" in nav
            else None
        ),
    }


async def _without_queue(
    staff: StaffContext,
    config: TenantConfig | None,
    local_now: datetime,
    nav: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Главная отеля без очереди в наборе (spec 0087 §4): карточки открытых разделов и
    список «Разделы» вместо быстрых действий — иначе страница была бы из одного приветствия."""
    return await _hero(staff, config, local_now, nav) | {
        "summary": None,
        "new_request_href": None,
        "queue_href": None,
        "requests_card": None,
        **await _section_cards(nav, config, local_now),
        "quick_title": "Разделы",
        "quick_actions": [item for key, item in nav.items() if key != "home"],
        "handover_numbers": None,
    }


def _escalation_notice(staff: StaffContext, config: TenantConfig | None) -> dict[str, str] | None:
    """Плашка «не выбрана служба эскалаций» — только менеджеру (#786).

    Чинит дыру администратор платформы онбордингом, но узнать о ней должен
    тот, кто отвечает за отель: остальным сотрудникам плашка — шум без действия.
    Отель без конфига плашку не получает: у него не работает бот целиком.
    """
    if staff.role_key is not StaffRole.MANAGER or config is None:
        return None
    if not config.escalation_choice_missing:
        return None
    return {"title": ESCALATION_NOTICE_TITLE, "text": ESCALATION_NOTICE_TEXT}


def _is_urgent_unclaimed(request: requests_api.ServiceRequestRead) -> bool:
    return request.is_urgent and request.status is requests_api.RequestStatus.NEW


def _urgent_summary(urgent: list[requests_api.ServiceRequestRead], now: datetime) -> dict[str, str]:
    """Строка-итог, пока есть невзятые срочные (#1223): сколько их, где и сколько ждёт старшая."""
    oldest = min(urgent, key=lambda r: r.created_at)
    where = f"комната {oldest.room_number}" if oldest.room_number else "комната не указана"
    fresh = now - oldest.created_at < timedelta(minutes=1)
    wait = "меньше минуты" if fresh else queue.age_label(oldest.created_at, now)
    if len(urgent) == 1:
        text = f"Срочная заявка ждёт: {where}, {wait}."
    else:
        word = plural(
            len(urgent), "срочная заявка ждёт", "срочные заявки ждут", "срочных заявок ждут"
        )
        text = f"{len(urgent)} {word}. Дольше всех — {where}, {wait}."
    return {"tone": "urgent", "icon": "warn", "text": text}


def _summary(tracked: bool, late_count: int, open_count: int) -> dict[str, str]:
    """Строка-итог без невзятых срочных: начать с просроченных или «просроченных нет»."""
    if tracked and late_count:
        word = plural(
            late_count, "просроченная заявка", "просроченные заявки", "просроченных заявок"
        )
        whom = "неё" if late_count == 1 else "них"
        return {"tone": "warn", "icon": "warn", "text": f"{late_count} {word}. Начните с {whom}."}
    if not open_count:
        return {"tone": "ok", "icon": "check", "text": "Открытых заявок нет — очередь пуста."}
    if tracked:
        return {"tone": "ok", "icon": "check", "text": "Просроченных заявок нет."}
    word = plural(open_count, "открытая заявка", "открытые заявки", "открытых заявок")
    return {"tone": "muted", "icon": "inbox", "text": f"{open_count} {word}."}


def _attention(
    requests: list[requests_api.ServiceRequestRead],
    *,
    overdue_ids: set[Any],
    stalled_ids: set[Any],
    raised_ids: set[Any],
    tracked: bool,
    names: dict[Any, str],
    deadlines: dict[Any, timedelta | None],
    complaints: dict[Any, complaint_cards.ComplaintLine],
    now: datetime,
    tenant_slug: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """«Требует внимания»: вкладки со счётчиками и строки дольше всех ждущих.

    Одна лента: невзятые срочные (#1223), затем старшие сверху; у строки —
    вкладки, в которых она видна (в каждой — не больше `ATTENTION_ROWS` первых).
    Переключает вкладки `home.js` без запроса к серверу; без JS видна вкладка
    по умолчанию.
    """
    new = requests_api.RequestStatus.NEW
    members: dict[str, list[requests_api.ServiceRequestRead]] = {
        "late": [r for r in requests if r.id in overdue_ids],
        "new": [r for r in requests if r.status is new],
        "progress": [r for r in requests if r.status is not new],
        "all": list(requests),
    }
    tabs: list[dict[str, Any]] = [
        {
            "key": key,
            "label": label,
            "empty": empty,
            "count": len(members[key]),
            "more": max(0, len(members[key]) - ATTENTION_ROWS),
            "warn": key == "late",
        }
        for key, label, empty in _TABS
        if key != "late" or tracked
    ]
    shown: dict[Any, list[str]] = {}
    for tab in tabs:
        first = sorted(members[tab["key"]], key=_attention_order)[:ATTENTION_ROWS]
        for request in first:
            shown.setdefault(request.id, []).append(tab["key"])
    rows = [
        _row(
            request,
            shown[request.id],
            overdue_ids | stalled_ids | raised_ids,
            raised_ids,
            names,
            deadlines[request.id],
            complaints.get(request.id),
            now,
            tenant_slug,
        )
        for request in sorted(requests, key=_attention_order)
        if request.id in shown
    ]
    return tabs, rows


def _deadlines(
    requests: list[requests_api.ServiceRequestRead],
    keys: dict[Any, str],
    config: TenantConfig | None,
) -> dict[Any, timedelta | None]:
    """Срок отеля по службе каждой заявки — тот же, по которому она просрочена."""
    return {
        r.id: config.reminder_delay_for(keys.get(r.category_id)) if config is not None else None
        for r in requests
    }


def _attention_order(request: requests_api.ServiceRequestRead) -> tuple[bool, datetime]:
    return not _is_urgent_unclaimed(request), request.created_at


def _row(
    request: requests_api.ServiceRequestRead,
    tabs: list[str],
    late_ids: set[Any],
    raised_ids: set[Any],
    names: dict[Any, str],
    deadline: timedelta | None,
    complaint: complaint_cards.ComplaintLine | None,
    now: datetime,
    tenant_slug: str,
) -> dict[str, Any]:
    """Строка: комната, суть, служба и номер, метка, сколько ждёт, кто взял.

    Возраст невзятой — от создания, взятой — от взятия: «в работе 5 мин»
    говорит о том, сколько её делают, а не сколько она живёт. Ссылка — в
    очередь поиском по номеру заявки (или комнате): там все её действия. Жалобу (spec 0119
    §3) очередь не двигает: читателю дел — ссылка на дело, остальным — что сделать.
    """
    is_new = request.status is requests_api.RequestStatus.NEW
    late = request.id in late_ids
    if is_new:
        tone, label = ("overdue", queue.OVERDUE_LABEL) if late else ("new", "Новая")
        since = request.created_at
    else:
        tone = "overdue" if late else "in_progress"
        label = queue.STALLED_LABEL if late else "В работе"
        since = request.claimed_at or request.created_at
    if request.id in raised_ids:
        label = guest_reminders.HOME_LABEL
    number = f"#{request.daily_number}" if request.daily_number is not None else None
    search = number or request.room_number or ""
    who = (request.claimed_by_display_name or "").strip()
    return {
        "id": str(request.id),
        "tabs": tabs,
        "room": request.room_number or "—",
        "summary": complaint.title if complaint is not None else request.summary,
        "meta": " · ".join(part for part in (names.get(request.category_id), number) if part),
        "tone": tone,
        "label": label,
        "late": late,
        "urgent": request.is_urgent,
        "wait": queue.age_label(since, now),
        # Кольцо — у невзятой: взятую уже делают, у неё — кто взял и сколько она в работе.
        "ring": home_cards.wait_ring(since, now, deadline) if is_new else None,
        "href": (complaint.href if complaint is not None else None)
        or queue_filters.queue_path(
            tenant_slug,
            tab=queue_filters.QUEUE_TAB_OPEN,
            category_key=None,
            mine=False,
            search=search,
        ),
        "can_claim": is_new and complaint is None,
        "case_href": complaint.href if complaint is not None else None,
        "case_label": complaint_cards.OPEN_LABEL,
        "is_complaint": complaint is not None,
        "assignee": who or None,
        "assignee_initials": "".join(word[0] for word in who.split()[:2]).upper(),
    }
