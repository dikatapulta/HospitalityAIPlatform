"""Вкладка «Отчёт» раздела «Жалобы» (spec 0119 §7; #1941): месяц жалоб числами и повторы.

Считает домен (`feedback_api.month_report`) и сам держит право по `by`; здесь — границы месяца
по поясу отеля и слова экрана. Слов гостя, мер и контактов в отчёте нет. Файл Excel —
`complaint_report_file.py`, маршруты — `complaints_pages.py`.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Final

from hospitality.modules.feedback import api as feedback_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import duration_label_ru, plural
from hospitality.staff_portal import complaint_rights as rights
from hospitality.staff_portal import complaints
from hospitality.staff_portal.changes import day_window_utc
from hospitality.staff_portal.memos_texts import month_text

# С 2020 года: от 0001-01 граница месяца по поясу отеля уходит за `date.min` (#1016).
_MONTH: Final = re.compile(r"(20[2-9]\d)-(0[1-9]|1[0-2])", re.ASCII)
_FIRST_MONTH: Final = date(2020, 1, 1)
DASH: Final = "—"
# В таблице «По службам» хватает «Не ясно», в заголовке повтора — нет.
_NO_SERVICE_TITLE: Final = "Служба не ясна"
# Новый итог снимает прежний ответ (`resolve_complaint`): «не решено» первого раза в счёт не идёт.
ANSWERS_NOTE: Final = (
    "Считается последний ответ гостя: дело закрыли заново — прежний ответ снят, "
    "гостя спрашивают ещё раз."
)


@dataclass(frozen=True)
class MonthView:
    """Отчёт месяца и всё, чтобы назвать его словами: `names` — службы по id."""

    hotel: str
    month: date
    today: date
    report: feedback_api.ComplaintMonthReport
    config: TenantConfig
    names: Mapping[uuid.UUID, str]

    @property
    def title(self) -> str:
        return month_text(self.month)

    def service(self, row: feedback_api.ComplaintReportRow) -> str:
        found = self.names.get(row.category_id) if row.category_id is not None else None
        return found or complaints.NO_SERVICE_LABEL

    def cause(self, row: feedback_api.ComplaintReportRow) -> str:
        return feedback_api.COMPLAINT_CAUSE_LABELS[row.cause]

    def where(self, ref: feedback_api.ComplaintRef) -> str:
        return complaints.where_label(ref, self.config) or complaints.NO_PLACE


@dataclass(frozen=True)
class Share:
    """Строка разбивки: служба или причина, сколько жалоб и сколько из них серьёзных."""

    label: str
    total: int
    serious: int


def hotel_today(config: TenantConfig) -> date:
    return utc_now().astimezone(config.tzinfo).date()


def parse_month(value: str | None, today: date) -> date | None:
    """`?month=2026-12` → 1 декабря 2026; без месяца — нынешний; кривой или будущий — `None`."""
    current = today.replace(day=1)
    if not value:
        return current
    matched = _MONTH.fullmatch(value)
    if matched is None:
        return None
    month = date(int(matched[1]), int(matched[2]), 1)
    return month if month <= current else None


async def load_month(staff: StaffContext, config: TenantConfig, month: date) -> MonthView:
    """Месяц отеля: с полуночи первого числа до полуночи следующего первого — по его поясу."""
    start, _ = day_window_utc(month, config.tzinfo)
    end, _ = day_window_utc(_next(month), config.tzinfo)
    return MonthView(
        hotel=staff.tenant_name,
        month=month,
        today=hotel_today(config),
        report=await feedback_api.month_report(start=start, end=end, by=rights.reader(staff)),
        config=config,
        names=await complaints.service_names(),
    )


def report_context(staff: StaffContext, view: MonthView) -> dict[str, Any]:
    """Контекст `complaint_report.html`."""
    slug = staff.tenant_slug
    previous, following = (view.month - timedelta(days=1)).replace(day=1), _next(view.month)
    current = view.today.replace(day=1)
    return {
        "tenant_name": staff.tenant_name,
        "tabs": complaints.tabs(slug, complaints.TAB_REPORT),
        "month_title": view.title,
        "is_running": view.month == current,
        "previous_href": _month_path(slug, previous) if previous >= _FIRST_MONTH else None,
        "next_href": _month_path(slug, following) if following <= current else None,
        "export_href": f"{rights.report_path(slug)}/export?month={view.month:%Y-%m}",
        "is_empty": view.report.total == 0,
        "figures": figures(view.report),
        "answers": answers(view.report),
        "answers_note": ANSWERS_NOTE,
        "breakdowns": [
            {"title": "По службам", "column": "Служба", "rows": shares(view, view.service)},
            {"title": "По причинам", "column": "Причина", "rows": shares(view, view.cause)},
        ],
        "repeat_threshold": feedback_api.COMPLAINT_REPEAT_THRESHOLD,
        "repeats": [
            {
                "title": _repeat_title(view, row),
                "count": f"{row.total} {plural(row.total, 'жалоба', 'жалобы', 'жалоб')}",
                "cases": [
                    {
                        "href": rights.case_path(slug, ref.id),
                        "number": ref.number,
                        "where": view.where(ref),
                    }
                    for ref in row.complaints
                ],
            }
            for row in repeats(view.report)
        ],
    }


def figures(report: feedback_api.ComplaintMonthReport) -> list[tuple[str, int | str]]:
    return [
        ("Всего жалоб", report.total),
        ("Серьёзных", report.serious),
        ("Взяли за", _duration(report.take_median_seconds)),
        ("Решили за", _duration(report.close_median_seconds)),
    ]


def answers(report: feedback_api.ComplaintMonthReport) -> list[tuple[str, int]]:
    return [(complaints.ANSWER_LABELS[answer], n) for answer, n in report.answers.items()]


def shares(view: MonthView, label: Callable[[feedback_api.ComplaintReportRow], str]) -> list[Share]:
    """Пары «служба и причина», сложенные по одной из них; больше жалоб — выше."""
    total: Counter[str] = Counter()
    serious: Counter[str] = Counter()
    for row in view.report.rows:
        total[label(row)] += row.total
        serious[label(row)] += row.serious
    found = [Share(name, count, serious[name]) for name, count in total.items()]
    return sorted(found, key=lambda share: (-share.total, share.label))


def repeats(
    report: feedback_api.ComplaintMonthReport,
) -> list[feedback_api.ComplaintReportRow]:
    return [row for row in report.rows if row.is_repeat]


def _repeat_title(view: MonthView, row: feedback_api.ComplaintReportRow) -> str:
    service = view.service(row)
    if service == complaints.NO_SERVICE_LABEL:
        service = _NO_SERVICE_TITLE
    return f"{service} · {view.cause(row)}"


def _duration(seconds: int | None) -> str:
    return DASH if seconds is None else duration_label_ru(seconds)


def _month_path(tenant_slug: str, month: date) -> str:
    return f"{rights.report_path(tenant_slug)}?month={month:%Y-%m}"


def _next(month: date) -> date:
    return (month + timedelta(days=31)).replace(day=1)
