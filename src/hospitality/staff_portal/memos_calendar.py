"""«График банкетов» (spec 0117 §6, #1902) — вкладка «Служебных записок»: месяц по дням, только дни
с банкетами. Дата, время, зал, название и гости; сумм нет — страницу видят и службы, которым
записки не положены (`memos_api.sees_calendar`). Ссылка на записку — только в строках автора
мероприятия (#1927): у остальных адреса записки в разметке нет.
"""

from __future__ import annotations

from datetime import date, timedelta
from itertools import groupby
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.home import date_label
from hospitality.staff_portal.memos import CALENDAR_TAB, base_path, card_href, tabs_context

# Дальше годы не листают: адрес с чужим числом открывает нынешний месяц.
_YEARS: Final = range(2020, 2101)


def parse_month(value: str | None, today: date) -> date:
    """`?month=2027-02` → первое число; пусто или не месяц — нынешний месяц отеля."""
    try:
        month = date.fromisoformat(f"{value}-01")
    except ValueError:
        return today.replace(day=1)
    return month if month.year in _YEARS else today.replace(day=1)


async def page_context(
    staff: StaffContext, config: TenantConfig, value: str | None
) -> dict[str, Any]:
    """Месяц графика; не виден — ERR-MEMO-001 (404) от модуля."""
    today = utc_now().astimezone(config.tzinfo).date()
    month = parse_month(value, today)
    banquets = await memos_api.banquet_calendar(staff, month)
    path = f"{base_path(staff.tenant_slug)}/{CALENDAR_TAB}"

    def href(day: date) -> str:
        return f"{path}?month={day:%Y-%m}"

    return {
        **await tabs_context(staff, CALENDAR_TAB),
        "texts": btexts,
        "intro": (
            btexts.CALENDAR_INTRO_PENDING
            if config.memo_banquets.calendar_shows_pending
            else btexts.CALENDAR_INTRO
        ),
        "month": texts.month_text(month).capitalize(),
        "previous": href(month - timedelta(days=1)),
        "next": href(month + timedelta(days=31)),
        "current": None if month == today.replace(day=1) else href(today),
        "days": [
            {
                "title": date_label(day),
                "today": day == today,
                "rows": [
                    {
                        **row.event.model_dump(include={"title", "start", "hall", "guests"}),
                        "pending": btexts.CALENDAR_PENDING if row.pending else None,
                        "href": card_href(staff, row.memo_id) if row.memo_id else None,
                    }
                    for row in rows
                ],
            }
            for day, rows in groupby(banquets, key=lambda row: row.event.day)
        ],
    }
