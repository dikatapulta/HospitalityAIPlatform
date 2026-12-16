"""«Сообщить о проблеме» (spec 0097): ссылка в подвале, форма без JS, список суперадмина.

Ссылка подвала несёт имя шаблона страницы (`footer_href`, зовёт `pages.hotel_page`), форма
принимает только имя из списка шаблонов кабинета (`rendering.PAGE_TEMPLATES`) — адрес с
запросом мог бы унести строку поиска или номер комнаты. Строку пишет и читает
`platform/staff_problem_reports.py` — без имени и без `user_id`. Маршруты — `problem_pages.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, tzinfo
from typing import Any, Final

from hospitality.platform import staff_problem_reports
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_problem_reports import TEXT_MAX_CHARS
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_staff_problem_report
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.rendering import PAGE_TEMPLATES, SUPPORT_EMAIL

logger = get_logger(module=__name__)

# Тексты (spec 0097 §5, вариант окна — docs/founder-review/2026-12-16-pr1055-problem-report.md).
TITLE: Final = "Сообщить о проблеме"
SUB: Final = (
    "Опишите, что случилось. Сообщение получит поддержка кабинета без вашего имени, поэтому "
    f"ответить вам мы не сможем. Нужен ответ — напишите на {SUPPORT_EMAIL}."
)
FIELD_LABEL: Final = "Что случилось?"
FIELD_HINT: Final = (
    "Например: «не открывается заявка» или «на телефоне не нажимается «Подписать»». Название "
    "экрана, с которого вы пришли, приложится само. Не пишите имена гостей и коллег и номера "
    "комнат."
)
SUBMIT: Final = "Отправить"
ERROR_EMPTY: Final = "Напишите, что случилось."
ERROR_LONG: Final = "Не длиннее {max} знаков — сейчас {count}."
ERROR_LIMIT: Final = (
    "На сегодня сообщений уже {limit}. Если сбой мешает работать, скажите менеджеру или "
    f"напишите на {SUPPORT_EMAIL}."
)
SENT: Final = "Спасибо — сообщение получила поддержка кабинета."
SENT_HINT: Final = "Если из-за сбоя стоит работа — скажите менеджеру."
AGAIN: Final = "Написать ещё"
HOME: Final = "На главную"

REPORTS_TITLE: Final = "Сообщения о проблемах"
REPORTS_SUB: Final = (
    "Что сотрудники написали кнопкой «Сообщить о проблеме» за {days}. Имён нет — только время, "
    "экран и текст."
)
REPORTS_EMPTY: Final = "Сообщений нет."
# Больше строк страница не показывает: разбор — раз в день, свежие сверху.
REPORTS_LIMIT: Final = 500

# Предел сотрудника за UTC-сутки (spec 0097 §2): защита таблицы от залпа, не учёт.
DAILY_LIMIT: Final = 20
_DAY_SECONDS: Final = 86_400
_SELF_TEMPLATES: Final = frozenset({"problem.html", "problem_reports.html"})


def form_href(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/problem"


def reports_href(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/problem/reports"


def enabled() -> bool:
    """Выключатель формы (`ENABLE_STAFF_PROBLEM_REPORT`); список суперадмина от него не зависит:
    строки, записанные до выключения, читаются до конца срока."""
    return get_settings().enable_staff_problem_report


def footer_href(tenant_slug: str, template: str) -> str | None:
    """Ссылка подвала страницы отеля; без выключателя, на самой форме и списке её нет."""
    if not enabled() or template in _SELF_TEMPLATES:
        return None
    return f"{form_href(tenant_slug)}?from={template.removesuffix('.html')}"


def known_page(page: str | None) -> str:
    """Имя шаблона страницы, если кабинет такой знает; иначе — пусто."""
    return page if page in PAGE_TEMPLATES else ""


@dataclass(frozen=True)
class Refusal:
    """Отказ формы: текст под полем и код ответа."""

    text: str
    status_code: int


def form_context(
    staff: StaffContext,
    *,
    page: str | None,
    text: str = "",
    error: str | None = None,
    sent: bool = False,
) -> dict[str, Any]:
    slug = staff.tenant_slug
    return {
        "title": TITLE,
        "page_sub": SUB,
        "action": form_href(slug),
        "page": known_page(page),
        "text": text,
        "text_max": TEXT_MAX_CHARS,
        "field_label": FIELD_LABEL,
        "field_hint": FIELD_HINT,
        "submit_label": SUBMIT,
        "error": error,
        "sent": sent,
        "sent_text": SENT,
        "sent_hint": SENT_HINT,
        "again_label": AGAIN,
        "again_href": form_href(slug),
        "home_label": HOME,
        "home_href": f"/staff/{slug}",
    }


async def submit(staff: StaffContext, *, text: str, page: str) -> Refusal | None:
    """Проверить и записать сообщение (внутри `tenant_context`, P-4); None — записано."""
    cleaned = text.strip()
    if not cleaned:
        return Refusal(ERROR_EMPTY, 422)
    if len(cleaned) > TEXT_MAX_CHARS:
        return Refusal(ERROR_LONG.format(max=TEXT_MAX_CHARS, count=len(cleaned)), 422)
    decision = await consume_rate_limit(
        "staff_problem_reports",
        f"{staff.tenant_id}:{staff.user_id}",
        limit=DAILY_LIMIT,
        window_seconds=_DAY_SECONDS,
    )
    if decision.available and not decision.allowed:
        logger.warning(
            "staff.problem_report_limit_reached", user_id=str(staff.user_id), limit=DAILY_LIMIT
        )
        return Refusal(ERROR_LIMIT.format(limit=DAILY_LIMIT), 429)
    await staff_problem_reports.record_report(cleaned, known_page(page))
    record_staff_problem_report()
    return None


async def reports_context(zone: tzinfo) -> dict[str, Any]:
    """Список суперадмина текущего отеля (внутри `tenant_context`); время — по отелю."""
    days = get_settings().messages_retention_days
    rows = await staff_problem_reports.list_reports(
        created_after=utc_now() - timedelta(days=days), limit=REPORTS_LIMIT
    )
    return {
        "title": REPORTS_TITLE,
        "page_sub": REPORTS_SUB.format(days=f"{days} {plural(days, 'день', 'дня', 'дней')}"),
        "empty": REPORTS_EMPTY,
        "rows": [
            {"created": format_local(row.created_at, zone), "page": row.page, "text": row.text}
            for row in rows
        ],
    }
