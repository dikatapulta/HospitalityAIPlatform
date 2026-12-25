"""Данные Opera в «Продажах» (spec 0100 §2, #1522): блок группы в карточке запроса и «Сегменты»
обзора.

«Блок в Opera» — в разделе «Группа»: отметки «Придержка в Opera» нет — блоки на те же даты
с кнопкой «Отметить придержку» (обычная отметка шага, её ставит менеджер); отметка есть — числа
блока и расхождения с запросом. «Сегменты: выручка номеров по Opera» — в обзоре отдела номеров:
по сегментам, источникам и компаниям и сверка с планом отдела. Отчёта ещё не было — блоков нет.
У данных Opera всегда подписано время отчёта; старый отчёт — с предупреждением, Fake-адаптер —
«Учебный режим» (spec 0100 §1). Данные — `modules/sales/api.py`; тексты — запись founder-review.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.humanize import plural
from hospitality.staff_portal.sales_views import day, moment, money

Kind = sales_api.BlockDifferenceKind

TRAINING: Final = "Учебный режим: данные Opera выдуманы."
REPORT_AT: Final = "По отчёту Opera от {when}."
REPORT_STALE: Final = "Отчёт Opera не обновлялся с {when} — сверьте в самой Opera."

BLOCK_TITLE: Final = "Блок в Opera"
CANDIDATES: Final = "Возможно, это блок вашей группы — даты совпадают. Узнали свой — отметьте его."
NO_CANDIDATES: Final = (
    "Подходящего блока на даты группы в отчёте Opera нет. Завели его — впишите код в «Шагах»."
)
MARK_BLOCK: Final = "Отметить придержку"
MARK_CONFIRM: Final = "Отметить шаг «Придержка в Opera» с кодом {code}?"
BLOCK_LINE: Final = "Блок {code}: {dates}, состояние {status}, срок снятия {cutoff}"
PICKED_UP: Final = "Подобрано {picked} из {rooms}"
NO_CUTOFF: Final = "не задан"
DIFFERENCES: Final = {
    Kind.MISSING: "Блока {code} нет в отчёте Opera — проверьте код в «Шагах» или блок в Opera.",
    Kind.STATUS: "Состояние блока в Opera — {status}: номера под группу он не держит.",
    Kind.DATES: "Даты: в Opera {pms}, в запросе {plan}.",
    Kind.ROOMS: "{what}: в Opera {pms}, в расчёте {plan}.",
    Kind.CUTOFF: "Срок снятия в Opera {pms} раньше срока придержки в запросе {plan}.",
}
ALL_ROOMS: Final = "Номеров всего"
SAME: Final = "Расхождений с запросом нет."
NOTHING_TO_COMPARE: Final = "В запросе нет дат или числа номеров — номера сверить не с чем."
UNMATCHED: Final = (
    "По категориям не сверено, только общее число: в настройках отдела нет кода Opera для {names}."
)

NIGHTS_CAPTION: Final = (
    "В клетке — нужно / свободно по отчёту Opera от {when}. Это не подтверждение: проверьте "
    "в Opera и отметьте «Проверено в PMS»."
)
NIGHTS_STALE: Final = "Отчёт Opera старый — свободных номеров могло стать меньше."
NIGHTS_SHORT: Final = "В выделенных клетках номеров по отчёту Opera не хватает."
NO_DATA: Final = "нет данных"

PRODUCTION_TITLE: Final = "Сегменты: выручка номеров по Opera"
PRODUCTION_TOTAL: Final = "Весь отель: {nights} {word}, {revenue}."
NOT_COVERED: Final = "За этот месяц в отчёте Opera данных нет."
MONTH_GOES_ON: Final = "Месяц ещё идёт: в отчёте Opera только прошедшие ночи."
PLAN_SHARE: Final = "Сегменты отдела ({names}) по Opera: {revenue} — {share} % плана ({plan})."
PLAN_NONE: Final = "Сегменты отдела ({names}) по Opera: {revenue}. План на месяц не задан."
PLAN_UNKNOWN: Final = (
    "С планом не сверено: в настройках отдела не отмечено, какие сегменты Opera он ведёт."
)
CONFIRMED: Final = "Подтверждено отделом за тот же месяц: {confirmed}."
NO_COMPANY: Final = "Частные лица и брони без компании"
OTHERS: Final = "Остальные: {n}"
MAX_COMPANIES: Final = 10


def _short(value: date) -> str:
    return value.strftime("%d.%m")


def _dates(values: Sequence[date]) -> str:
    if len(values) == 1:
        return day(values[0])
    return f"{_short(values[0])}–{day(values[-1])}"


def _report(report: sales_api.PmsReportState, config: TenantConfig) -> dict[str, Any]:
    text = REPORT_STALE if report.stale else REPORT_AT
    return {
        "text": text.format(when=moment(report.taken_at, config)),
        "stale": report.stale,
        "training": TRAINING if report.training else None,
    }


def _block_line(block: sales_api.BlockRead) -> str:
    return BLOCK_LINE.format(
        code=block.code,
        dates=_dates((block.arrival, block.departure)),
        status=block.status,
        cutoff=day(block.cutoff) if block.cutoff else NO_CUTOFF,
    )


def _difference(item: sales_api.BlockDifference, check: sales_api.BlockCheck) -> str:
    template = DIFFERENCES[item.kind]
    if item.kind is Kind.ROOMS:
        return template.format(
            what=item.room_type or ALL_ROOMS, pms=item.pms_rooms, plan=item.plan_rooms
        )
    if item.kind in {Kind.DATES, Kind.CUTOFF}:
        return template.format(pms=_dates(item.pms_dates), plan=_dates(item.plan_dates))
    return template.format(code=check.code, status=check.block.status if check.block else "")


def _count(value: int | None) -> str:
    return "—" if value is None else str(value)


def block_section(
    check: sales_api.BlockCheck | None, config: TenantConfig
) -> dict[str, Any] | None:
    """«Блок в Opera» раздела «Группа»; отчёта о блоках нет — None."""
    if check is None:
        return None
    block, note = check.block, None
    if block is not None and not check.rooms_compared:
        note = NOTHING_TO_COMPARE
    elif block is not None and not check.differences:
        note = SAME
    return {
        "title": BLOCK_TITLE,
        "report": _report(check.report, config),
        "differences": [_difference(item, check) for item in check.differences],
        "note": note,
        "unmatched": UNMATCHED.format(names=", ".join(f"«{name}»" for name in check.unmatched))
        if check.unmatched
        else None,
        "line": _block_line(block) if block else None,
        "picked_up": PICKED_UP.format(picked=block.picked_up, rooms=block.rooms) if block else None,
        "rows": [
            {
                "label": row.room_type,
                "rooms": row.rooms,
                "picked_up": row.picked_up,
                "arrived": _count(row.arrived),
                "cancelled": _count(row.cancelled),
            }
            for row in (block.room_types if block else ())
        ],
        "suggest": (CANDIDATES if check.candidates else NO_CANDIDATES)
        if check.code is None
        else None,
        "mark": MARK_BLOCK,
        "candidates": [
            {
                "line": f"{_block_line(item)}, номеров {item.rooms}",
                "payload": {"key": sales_api.MilestoneKey.OPERA_BLOCK.value, "value": item.code},
                "confirm": MARK_CONFIRM.format(code=item.code),
            }
            for item in check.candidates
        ],
    }


def night_cell(cell: sales_api.NightCell, *, by_type: bool) -> dict[str, Any]:
    """Клетка «ночь × категория»: без отчёта по категориям — только сколько нужно."""
    if not by_type:
        return {"text": str(cell.needed), "short": False}
    # Меньше нуля у Opera — овербукинг: для группы это «мест нет».
    free = NO_DATA if cell.pms_free is None else str(max(cell.pms_free, 0))
    return {"text": f"{cell.needed} / {free}", "short": cell.short}


def night_notes(table: sales_api.NightTable, config: TenantConfig) -> list[str]:
    """Подписи под таблицей ночей, когда отчёт по категориям есть."""
    report = table.by_type
    if report is None:
        return []
    notes = [NIGHTS_CAPTION.format(when=moment(report.taken_at, config))]
    if any(cell.short for row in table.rows for cell in row.cells):
        notes.insert(0, NIGHTS_SHORT)
    if report.stale:
        notes.append(NIGHTS_STALE)
    if report.training:
        notes.append(TRAINING)
    return notes


def _share(part: Decimal, whole: Decimal) -> str:
    return f"{round(part * 100 / whole)}" if whole > 0 else "—"


def _line(label: str, nights: int, revenue: Decimal, total: Decimal) -> dict[str, str]:
    return {
        "label": label,
        "nights": str(nights),
        "revenue": money(revenue),
        "rate": money(round(revenue / nights, 0)) if nights else "—",
        "share": _share(revenue, total),
    }


def _table(
    title: str, rows: Sequence[sales_api.ProductionLine], total: Decimal, *, limit: int | None
) -> dict[str, Any]:
    shown = rows if limit is None else rows[:limit]
    rest = rows[len(shown) :]
    lines = [_line(r.label or NO_COMPANY, r.room_nights, r.revenue, total) for r in shown]
    if rest:
        lines.append(
            _line(
                OTHERS.format(n=len(rest)),
                sum(r.room_nights for r in rest),
                sum((r.revenue for r in rest), Decimal(0)),
                total,
            )
        )
    return {"title": title, "rows": lines}


def _plan(
    data: sales_api.ProductionRead, overview: sales_api.Overview, config: TenantConfig
) -> list[str]:
    """Сверка плана с Opera: только сегменты отдела; «Подтверждено» — когда оно по ночам."""
    if data.plan_revenue is None:
        return [PLAN_UNKNOWN]
    names, revenue = ", ".join(data.plan_segments), money(data.plan_revenue)
    lines = [
        PLAN_SHARE.format(
            names=names,
            revenue=revenue,
            share=_share(data.plan_revenue, overview.plan),
            plan=money(overview.plan),
        )
        if overview.plan
        else PLAN_NONE.format(names=names, revenue=revenue)
    ]
    if data.month_over and config.sales.plan_basis == "stay":
        lines.append(CONFIRMED.format(confirmed=money(overview.confirmed)))
    return lines


def production_section(
    data: sales_api.ProductionRead | None, overview: sales_api.Overview, config: TenantConfig
) -> dict[str, Any] | None:
    """«Сегменты: выручка номеров по Opera» обзора; отчёта ещё не было — None."""
    if data is None:
        return None
    section: dict[str, Any] = {
        "title": PRODUCTION_TITLE,
        "report": _report(data.report, config),
        "lines": [NOT_COVERED],
        "tables": [],
    }
    if not data.covered:
        return section
    word = plural(data.room_nights, "ночь", "ночи", "ночей")
    section["lines"] = [
        PRODUCTION_TOTAL.format(nights=data.room_nights, word=word, revenue=money(data.revenue)),
        *([] if data.month_over else [MONTH_GOES_ON]),
        *_plan(data, overview, config),
    ]
    section["tables"] = [
        _table("По сегментам", data.segments, data.revenue, limit=None),
        _table("По источникам", data.sources, data.revenue, limit=None),
        _table("По компаниям и агентствам", data.companies, data.revenue, limit=MAX_COMPANIES),
    ]
    return section
