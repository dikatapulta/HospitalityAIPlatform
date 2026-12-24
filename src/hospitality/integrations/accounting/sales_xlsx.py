"""«Данные счёта» и «Строки для акта» листом Excel — направление «продажи» (spec 0100 §5).

Это листы для переноса бухгалтером в 1С, а не файл загрузки: загрузит ли их 1С сама, зависит
от конфигурации отеля и до пробы на копии базы не обещается. Поэтому раскладка — для глаз:
шапка «надпись — значение» (надпись — в объединённых A–B, значение — в C: в узком столбце
«№» надпись обрезалась бы), под ней таблица строк и «Итого». Значения — ровно из снимка,
адаптер ничего не считает. Количество, ночей, цена, скидка и сумма — числами (деньги —
денежным форматом), всё прочее — текстом: БИН/ИИН и ИИК с ведущим нулём целы, «=…» — строка.
Надписи и имена файлов — здесь же, у Fake те же имена.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Final

from hospitality.integrations.accounting.xlsx import (
    XLSX_CONTENT_TYPE,
    Cell,
    CellStyle,
    build_sheet,
    filename_part,
)
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.accounting.sales import InvoiceRequest, SaleLines

INVOICE_TITLE: Final = "Данные счёта для 1С"
SALE_LINES_TITLE: Final = "Строки для акта"
INVOICE_COLUMNS: Final = ("№", "Услуга", "Период", "Ед.", "Количество", "Цена", "Скидка", "Сумма")
SALE_LINES_COLUMNS: Final = (
    "№",
    "Гость",
    "Номер",
    "Заезд",
    "Выезд",
    "Ночей",
    "Цена за ночь",
    "Сумма",
)
TOTAL: Final = "Итого"
NO_CONTRACT: Final = "не заключён"
_INVOICE_WIDTHS: Final = (6, 44, 24, 10, 12, 14, 12, 16)
_SALE_LINES_WIDTHS: Final = (6, 36, 10, 12, 12, 8, 14, 16)

_LABEL: Final = CellStyle(bold=True)
_PLAIN: Final = CellStyle()
_HEAD: Final = CellStyle(bold=True, border=True, center=True, wrap=True)
_BOX_TEXT: Final = CellStyle(border=True, wrap=True)
_BOX_NUMBER: Final = CellStyle(border=True)
_BOX_MONEY: Final = CellStyle(border=True, money=True)
_BOX_TOTAL: Final = CellStyle(border=True, bold=True, money=True)


def invoice_filename(invoice: InvoiceRequest, extension: str) -> str:
    """«Данные счёта КП П-17-2 от 23.12.2026.xlsx» — одно имя у всех адаптеров."""
    reference = filename_part(invoice.reference)
    return f"Данные счёта {reference} от {invoice.composed_on:%d.%m.%Y}.{extension}"


def sale_lines_filename(sale: SaleLines, extension: str) -> str:
    """«Строки для акта П-17 от 23.12.2026.xlsx» — одно имя у всех адаптеров."""
    reference = filename_part(sale.reference)
    return f"Строки для акта {reference} от {sale.composed_on:%d.%m.%Y}.{extension}"


def vat_text(prices_include_vat: bool) -> str:
    return "с НДС" if prices_include_vat else "без НДС"


def _day(value: date) -> str:
    return f"{value:%d.%m.%Y}"


# Шапка «надпись — значение» начинается со второй строки листа: первая — заголовок.
_FIRST_PAIR_ROW: Final = 2


def _pairs(pairs: Sequence[tuple[str, str]]) -> list[list[Cell | None]]:
    return [[Cell(label, _LABEL), None, Cell(value, _PLAIN)] for label, value in pairs]


def _pair_merges(count: int) -> list[str]:
    """Надпись шапки — в объединённых A–B каждой строки пары."""
    return [f"A{row}:B{row}" for row in range(_FIRST_PAIR_ROW, _FIRST_PAIR_ROW + count)]


def _head(columns: Sequence[str]) -> list[Cell | None]:
    return [Cell(name, _HEAD) for name in columns]


def _total(total: Decimal, width: int) -> list[Cell | None]:
    return [None, Cell(TOTAL, _LABEL), *[None] * (width - 3), Cell(total, _BOX_TOTAL)]


def render_invoice_request_xlsx(invoice: InvoiceRequest) -> ExportFile:
    """Шапка счёта, строки, «Итого»: тот же снимок — те же байты."""
    payer = invoice.payer
    pairs = [
        ("Коммерческое предложение", invoice.reference),
        ("Дата", _day(invoice.composed_on)),
        ("Плательщик", payer.company_name),
        ("БИН/ИИН", payer.bin_iin),
        ("Адрес", payer.address),
        ("ИИК", payer.iik),
        ("БИК", payer.bik),
        ("Банк", payer.bank_name),
        ("Заказчик", invoice.customer),
        ("Получатель услуг", invoice.recipient),
        ("Договор", invoice.contract or NO_CONTRACT),
        ("Цены", vat_text(invoice.prices_include_vat)),
    ]
    rows: list[Sequence[Cell | None]] = [
        [Cell(INVOICE_TITLE, _LABEL)],
        *_pairs(pairs),
        [],
        _head(INVOICE_COLUMNS),
    ]
    for number, line in enumerate(invoice.lines, start=1):
        period = (
            f"{_day(line.period_from)}–{_day(line.period_to)}"
            if line.period_from and line.period_to
            else ""
        )
        rows.append(
            [
                Cell(str(number), _BOX_NUMBER),
                Cell(line.service, _BOX_TEXT),
                Cell(period, _BOX_TEXT),
                Cell(line.unit, _BOX_TEXT),
                Cell(line.quantity, _BOX_NUMBER),
                Cell(line.price, _BOX_MONEY),
                Cell(line.discount, _BOX_MONEY),
                Cell(line.amount, _BOX_MONEY),
            ]
        )
    rows.append(_total(invoice.total, len(INVOICE_COLUMNS)))
    return ExportFile(
        filename=invoice_filename(invoice, "xlsx"),
        content_type=XLSX_CONTENT_TYPE,
        content=build_sheet(
            "Данные счёта", rows, widths=_INVOICE_WIDTHS, merges=_pair_merges(len(pairs))
        ),
    )


def render_sale_lines_xlsx(sale: SaleLines) -> ExportFile:
    """Шапка, строка на гостя или номер, «Итого»: тот же снимок — те же байты."""
    pairs = [
        ("Запрос", sale.reference),
        ("Дата", _day(sale.composed_on)),
        ("Заказчик", sale.customer),
        ("Цены", vat_text(sale.prices_include_vat)),
    ]
    rows: list[Sequence[Cell | None]] = [
        [Cell(SALE_LINES_TITLE, _LABEL)],
        *_pairs(pairs),
        [],
        _head(SALE_LINES_COLUMNS),
    ]
    for number, line in enumerate(sale.lines, start=1):
        rows.append(
            [
                Cell(str(number), _BOX_NUMBER),
                Cell(line.guest, _BOX_TEXT),
                Cell(line.room, _BOX_TEXT),
                Cell(_day(line.check_in), _BOX_TEXT),
                Cell(_day(line.check_out), _BOX_TEXT),
                Cell(Decimal(line.nights), _BOX_NUMBER),
                Cell(line.price, _BOX_MONEY),
                Cell(line.amount, _BOX_MONEY),
            ]
        )
    rows.append(_total(sale.total, len(SALE_LINES_COLUMNS)))
    return ExportFile(
        filename=sale_lines_filename(sale, "xlsx"),
        content_type=XLSX_CONTENT_TYPE,
        content=build_sheet(
            SALE_LINES_TITLE, rows, widths=_SALE_LINES_WIDTHS, merges=_pair_merges(len(pairs))
        ),
    )
