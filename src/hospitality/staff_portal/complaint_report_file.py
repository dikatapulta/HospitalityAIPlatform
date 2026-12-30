"""«Скачать Excel» вкладки «Отчёт» раздела «Жалобы» (spec 0119 §7, NG-5; #1941).

Два листа: числа месяца и список дел — номер, место, служба, причина, тяжесть, времена и ответ
гостя. Слов гостя, мер, итога и контактов в файле нет: он уходит из кабинета, где чтение дела
стережёт право. Файл не хранится; те же данные — те же байты.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Final

from hospitality.shared.xlsx import Cell, CellStyle, Sheet, build_book
from hospitality.staff_portal import complaint_report, complaints

REPORT_SHEET: Final = "Отчёт"
CASES_SHEET: Final = "Жалобы"
TITLE: Final = "Жалобы гостей, {month}"
COMPOSED: Final = "Составлено {date}. Отменённые жалобы (дубль, ошибка) не считаются."
MEDIAN_NOTE: Final = "«Взяли за» и «Решили за» — медиана: половина жалоб быстрее, половина дольше."
CASES_HEADER: Final = (
    "№", "Записана", "Место", "Служба", "Причина", "Тяжесть", "Состояние", "Взяли", "Закрыли",
    "Ответ гостя", "Откуда",
)  # fmt: skip

_BOLD: Final = CellStyle(bold=True)
_HEAD: Final = CellStyle(bold=True, border=True, center=True, wrap=True)
_BODY: Final = CellStyle(border=True, wrap=True)

_Row = Sequence[Cell | None]


def filename(view: complaint_report.MonthView) -> str:
    """«Жалобы декабрь 2026.xlsx»."""
    return f"Жалобы {view.title}.xlsx"


def render(view: complaint_report.MonthView) -> bytes:
    return build_book([_report_sheet(view), _cases_sheet(view)])


def _row(*values: str | int) -> _Row:
    return [Cell(Decimal(value) if isinstance(value, int) else value, _BODY) for value in values]


def _table(title: str, header: Sequence[str], rows: Iterable[_Row]) -> list[_Row]:
    return [[], [Cell(title, _BOLD)], _header(header), *rows]


def _header(names: Sequence[str]) -> _Row:
    return [Cell(name, _HEAD) for name in names]


def _report_sheet(view: complaint_report.MonthView) -> Sheet:
    report = view.report
    rows: list[_Row] = [
        [Cell(view.hotel, _BOLD)],
        [Cell(TITLE.format(month=view.title), _BOLD)],
        [Cell(COMPOSED.format(date=f"{view.today:%d.%m.%Y}"))],
        [Cell(MEDIAN_NOTE)],
        [Cell(complaint_report.ANSWERS_NOTE)],
        [],
        *(_row(label, value) for label, value in complaint_report.figures(report)),
        *_table(
            "Ответы гостей",
            ("Ответ", "Жалоб"),
            (_row(label, count) for label, count in complaint_report.answers(report)),
        ),
    ]
    for title, column, label in (
        ("По службам", "Служба", view.service),
        ("По причинам", "Причина", view.cause),
    ):
        shares = complaint_report.shares(view, label)
        rows += _table(
            title,
            (column, "Жалоб", "Серьёзных"),
            (_row(share.label, share.total, share.serious) for share in shares),
        )
    rows += _table(
        "Повторы",
        ("Служба", "Причина", "Жалоб", "Номера и места"),
        (
            _row(
                view.service(row),
                view.cause(row),
                row.total,
                "\n".join(f"№{ref.number} — {view.where(ref)}" for ref in row.complaints),
            )
            for row in complaint_report.repeats(report)
        ),
    )
    return Sheet(REPORT_SHEET, rows, widths=(34, 26, 12, 44))


def _cases_sheet(view: complaint_report.MonthView) -> Sheet:
    def moment(value: datetime | None) -> str:
        return "" if value is None else complaints.moment_label(value, view.config)

    found = sorted(
        ((row, ref) for row in view.report.rows for ref in row.complaints),
        key=lambda pair: pair[1].number,
    )
    body = [
        _row(
            ref.number,
            moment(ref.created_at),
            view.where(ref),
            view.service(row),
            view.cause(row),
            complaints.SEVERITY_LABELS[ref.severity],
            complaints.STATE_LABELS[ref.state],
            moment(ref.taken_at),
            moment(ref.closed_at),
            complaints.ANSWER_LABELS[ref.guest_answer] if ref.guest_answer is not None else "",
            complaints.SOURCE_LABELS[ref.source],
        )
        for row, ref in found
    ]
    return Sheet(
        CASES_SHEET,
        [_header(CASES_HEADER), *body],
        widths=(7, 17, 24, 22, 20, 12, 12, 17, 17, 20, 24),
        landscape=True,
    )
