"""Блок «Отель и рынок» обзора «Продаж» и «Загрузить отчёт о рынке» (spec 0100 §8, #1525).

Блок — снимок отчёта, период которого кончается в месяце обзора отдела номеров; без
загруженного отчёта блока нет. Форма — руководителю отдела номеров (`settings`). С Fake-адаптером
блок и форма пишут «Учебный режим» (spec 0100 §1). Данные — `modules/sales/api.py`; тексты —
запись founder-review этой задачи.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.shared.humanize import month_day_ru
from hospitality.shared.ports.market_report import get_market_report_reader
from hospitality.staff_portal.sales_views import day, money

TITLE: Final = "Отель и рынок"
PERIOD: Final = "{start} — {end} · по отчёту о рынке, загружен {uploaded}"
INDEX_HINT: Final = "Индекс — отель к рынку × 100: выше 100 — лучше рынка, ниже — хуже."
TRAINING_BLOCK: Final = "Учебный режим: отчёт прочитан как простой CSV, а не файл STR."
UPLOAD: Final = "Загрузить отчёт о рынке"
UPLOAD_HINT: Final = (
    "Файл отчёта, который отдел уже получает. Хранятся только числа — сам файл не сохраняется."
)
TRAINING_UPLOAD: Final = (
    "Учебный режим: пока принимается простой CSV — строка заголовка и строка чисел, колонки "
    "period_start, period_end, currency, hotel_occupancy, hotel_adr, hotel_revpar, "
    "market_occupancy, market_adr, market_revpar."
)


def _percent(value: Decimal) -> str:
    return f"{value:.1f}".replace(".", ",") + "\u00a0%"


def _amount(value: Decimal, currency: str) -> str:
    text = money(value)
    return text if currency == "KZT" else text.replace("₸", currency)


def _index(value: Decimal) -> str:
    return f"{value:.1f}".replace(".", ",") if value else "—"


def market_block(report: sales_api.MarketReportRead | None, tzinfo: Any) -> dict[str, Any] | None:
    if report is None:
        return None
    currency = report.currency
    return {
        "title": TITLE,
        "period": PERIOD.format(
            start=month_day_ru(report.period_start),
            end=f"{month_day_ru(report.period_end)} {report.period_end.year}",
            uploaded=day(report.uploaded_at.astimezone(tzinfo).date()),
        ),
        "rows": [
            {
                "label": "Загрузка",
                "hotel": _percent(report.hotel_occupancy),
                "market": _percent(report.market_occupancy),
                "index": _index(report.occupancy_index),
            },
            {
                "label": "Средняя цена ночи",
                "hotel": _amount(report.hotel_adr, currency),
                "market": _amount(report.market_adr, currency),
                "index": _index(report.adr_index),
            },
            {
                "label": "Доход на номер",
                "hotel": _amount(report.hotel_revpar, currency),
                "market": _amount(report.market_revpar, currency),
                "index": _index(report.revpar_index),
            },
        ],
        "hint": INDEX_HINT,
        "training": TRAINING_BLOCK if report.backend == "fake" else None,
    }


def market_form(
    actor: sales_api.SalesActor, department: sales_api.SalesDepartment
) -> dict[str, Any] | None:
    if department is not sales_api.MARKET_DEPARTMENT:
        return None
    if not sales_api.can_upload_market_report(actor):
        return None
    backend = get_market_report_reader().backend
    return {
        "label": UPLOAD,
        "hint": UPLOAD_HINT,
        "training": TRAINING_UPLOAD if backend == "fake" else None,
    }
