"""Контракт направления «продажи» — «Данные счёта» и «Строки для акта» (R-7, ADR-007, spec 0100 §5).

Один набор на все адаптеры: Excel читается как настоящий .xlsx (тексты и числа ячеек по
порядку листа), Fake — как JSON снимка. Ниже контракта — проверки снимков и раскладка
Excel: шапка «надпись — значение», таблица и «Итого».
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree

import pytest
from pydantic import ValidationError

from hospitality.integrations.accounting import FakeAccountingAdapter, OneCXlsxAccountingAdapter
from hospitality.integrations.accounting.xlsx import XLSX_CONTENT_TYPE
from hospitality.shared.ports.accounting.core import CounterpartyRequisites, CounterpartyRow
from hospitality.shared.ports.accounting.port import AccountingPort
from hospitality.shared.ports.accounting.sales import (
    InvoiceLine,
    InvoiceRequest,
    SaleLine,
    SaleLines,
)
from tests.test_accounting_port_acts import Seen, read_cells

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
PAYER = CounterpartyRequisites(
    company_name="ТОО «Арман»",
    bin_iin="040140000385",
    address="Алматы, пр. Абая 10",
    iik="KZ86125KZT5004100100",
    bik="HSBKKZKX",
    bank_name="АО «Народный Банк Казахстана»",
)


def invoice(
    *, contract: str = "№ 12 от 01.12.2026", payer: CounterpartyRequisites = PAYER
) -> InvoiceRequest:
    return InvoiceRequest(
        reference="КП П-17/2",
        composed_on=date(2026, 12, 23),
        payer=payer,
        customer="ТОО «Арман»",
        recipient="Группа «Конференция»",
        contract=contract,
        prices_include_vat=True,
        lines=(
            InvoiceLine(
                service="Проживание, стандарт",
                period_from=date(2026, 12, 20),
                period_to=date(2026, 12, 23),
                unit="ночь",
                quantity=Decimal("30"),
                price=Decimal("25000.00"),
                discount=Decimal("15000.00"),
                amount=Decimal("735000.00"),
            ),
            InvoiceLine(
                service="Аренда зала «Алтай»",
                unit="час",
                quantity=Decimal("4"),
                price=Decimal("20000.00"),
                amount=Decimal("80000.00"),
            ),
        ),
        total=Decimal("815000.00"),
    )


def sale_lines() -> SaleLines:
    return SaleLines(
        reference="П-17",
        composed_on=date(2026, 12, 24),
        customer="ТОО «Арман»",
        prices_include_vat=False,
        lines=(
            SaleLine(
                guest="Иванов Иван",
                room="512",
                check_in=date(2026, 12, 20),
                check_out=date(2026, 12, 23),
                nights=3,
                price=Decimal("25000.00"),
                amount=Decimal("75000.00"),
            ),
            SaleLine(
                guest="",
                room="514",
                check_in=date(2026, 12, 21),
                check_out=date(2026, 12, 23),
                nights=2,
                price=Decimal("25000.00"),
                amount=Decimal("50000.00"),
            ),
        ),
        total=Decimal("125000.00"),
    )


def _xlsx_seen(content: bytes) -> Seen:
    values = list(read_cells(content).values())
    return Seen(
        texts=[value for value in values if isinstance(value, str)],
        numbers=[value for value in values if isinstance(value, Decimal)],
    )


def _json_invoice_seen(content: bytes) -> Seen:
    payload = json.loads(content)
    payer = payload["payer"]
    texts = [payload["reference"], *(payer[key] for key in CounterpartyRequisites.model_fields)]
    texts += [payload["customer"], payload["recipient"]]
    texts.append(payload["contract"])
    numbers: list[Decimal] = []
    for line in payload["lines"]:
        texts += [line["service"], line["unit"]]
        numbers += [Decimal(line[key]) for key in ("quantity", "price", "discount", "amount")]
    return Seen(texts, [*numbers, Decimal(payload["total"])])


def _json_sale_seen(content: bytes) -> Seen:
    payload = json.loads(content)
    texts = [payload["reference"], payload["customer"]]
    numbers: list[Decimal] = []
    for line in payload["lines"]:
        texts += [line["guest"], line["room"]]
        numbers += [Decimal(line["nights"]), Decimal(line["price"]), Decimal(line["amount"])]
    return Seen(texts, [*numbers, Decimal(payload["total"])])


@dataclass(frozen=True)
class Case:
    make: Callable[[], AccountingPort]
    invoice_seen: Callable[[bytes], Seen]
    sale_seen: Callable[[bytes], Seen]
    extension: str


CASES = {
    "onec_xlsx": Case(OneCXlsxAccountingAdapter, _xlsx_seen, _xlsx_seen, ".xlsx"),
    "fake": Case(FakeAccountingAdapter, _json_invoice_seen, _json_sale_seen, ".json"),
}


@pytest.fixture(params=list(CASES))
def case(request: pytest.FixtureRequest) -> Case:
    return CASES[request.param]


def _in_order(needles: Sequence[object], haystack: Sequence[object]) -> bool:
    """`needles` встречаются в `haystack` в том же порядке (между ними — что угодно)."""
    rest = iter(haystack)
    return all(any(item == needle for item in rest) for needle in needles)


async def test_invoice_has_snapshot_values_in_order(case: Case) -> None:
    doc = invoice()

    seen = case.invoice_seen((await case.make().export_invoice_request(doc)).content)

    payer = doc.payer
    assert _in_order(
        [
            doc.reference,
            payer.company_name,
            payer.bin_iin,
            payer.address,
            payer.iik,
            payer.bik,
            payer.bank_name,
            doc.customer,
            doc.recipient,
            doc.contract,
            *(text for line in doc.lines for text in (line.service, line.unit)),
        ],
        seen.texts,
    )
    assert _in_order(
        [
            *(
                value
                for line in doc.lines
                for value in (line.quantity, line.price, line.discount, line.amount)
            ),
            doc.total,
        ],
        seen.numbers,
    )


async def test_invoice_values_are_text_as_given(case: Case) -> None:
    """Ведущий ноль БИН/ИИН цел, формула из реквизитов — строка."""
    payer = PAYER.model_copy(update={"company_name": '=HYPERLINK("http://evil","x")'})

    seen = case.invoice_seen(
        (await case.make().export_invoice_request(invoice(payer=payer))).content
    )

    assert '=HYPERLINK("http://evil","x")' in seen.texts and "040140000385" in seen.texts


async def test_invoice_filename_and_same_bytes(case: Case) -> None:
    adapter = case.make()

    first = await adapter.export_invoice_request(invoice())
    second = await adapter.export_invoice_request(invoice())

    assert first.filename == f"Данные счёта КП П-17-2 от 23.12.2026{case.extension}"
    assert first.content == second.content


async def test_sale_lines_have_snapshot_values_in_order(case: Case) -> None:
    doc = sale_lines()

    seen = case.sale_seen((await case.make().export_sale_lines(doc)).content)

    assert _in_order([doc.reference, doc.customer, "Иванов Иван", "512", "514"], seen.texts)
    assert _in_order(
        [
            *(
                value
                for line in doc.lines
                for value in (Decimal(line.nights), line.price, line.amount)
            ),
            doc.total,
        ],
        seen.numbers,
    )


async def test_sale_lines_filename_and_same_bytes(case: Case) -> None:
    adapter = case.make()

    first = await adapter.export_sale_lines(sale_lines())
    second = await adapter.export_sale_lines(sale_lines())

    assert first.filename == f"Строки для акта П-17 от 24.12.2026{case.extension}"
    assert first.content == second.content


# --- снимки -------------------------------------------------------------------------


def test_invoice_total_must_be_the_sum_of_lines() -> None:
    with pytest.raises(ValidationError, match="sum of its lines"):
        InvoiceRequest.model_validate({**invoice().model_dump(), "total": Decimal("1.00")})
    with pytest.raises(ValidationError, match="no lines"):
        InvoiceRequest.model_validate({**invoice().model_dump(), "lines": (), "total": 0})


def test_invoice_line_period_has_both_ends() -> None:
    line = invoice().lines[0].model_dump()
    with pytest.raises(ValidationError, match="both ends"):
        InvoiceLine.model_validate({**line, "period_to": None})
    with pytest.raises(ValidationError, match="before it starts"):
        InvoiceLine.model_validate({**line, "period_to": date(2026, 12, 19)})


def test_sale_line_nights_match_dates_and_name_something() -> None:
    line = sale_lines().lines[0].model_dump()
    with pytest.raises(ValidationError, match="nights"):
        SaleLine.model_validate({**line, "nights": 2})
    with pytest.raises(ValidationError, match="guest or a room"):
        SaleLine.model_validate({**line, "guest": "", "room": ""})
    with pytest.raises(ValidationError, match="sum of its lines"):
        SaleLines.model_validate({**sale_lines().model_dump(), "total": Decimal("1.00")})
    with pytest.raises(ValidationError, match="no lines"):
        SaleLines.model_validate({**sale_lines().model_dump(), "lines": (), "total": 0})


def test_snapshot_error_does_not_carry_its_input() -> None:
    """Текст отказа уходит в журнал и Sentry: ФИО гостя и реквизитов плательщика в нём нет."""
    line = {**sale_lines().lines[0].model_dump(), "guest": "Сейткали Айгерим", "nights": 5}
    with pytest.raises(ValidationError) as sale_error:
        SaleLine.model_validate(line)
    payer = {**PAYER.model_dump(), "bin_iin": 40140000385}
    with pytest.raises(ValidationError) as invoice_error:
        InvoiceRequest.model_validate({**invoice().model_dump(), "payer": payer})

    assert "Сейткали" not in str(sale_error.value)
    assert "40140000385" not in str(invoice_error.value)
    assert "Арман" not in str(invoice_error.value)


# --- Excel для 1С -------------------------------------------------------------------


def _sheet_xml(content: bytes) -> ElementTree.Element:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))


def _merges(content: bytes) -> list[str]:
    """Объединённые ячейки листа: надпись шапки не обрезается узким столбцом «№» (#1719)."""
    return [cell.attrib["ref"] for cell in _sheet_xml(content).iter(f"{_MAIN}mergeCell")]


async def test_xlsx_invoice_layout() -> None:
    exported = await OneCXlsxAccountingAdapter().export_invoice_request(invoice(contract=""))

    cells = read_cells(exported.content)
    assert exported.content_type == XLSX_CONTENT_TYPE
    assert cells["A1"] == "Данные счёта для 1С"
    labels = {cells[f"A{n}"]: cells[f"C{n}"] for n in range(2, 14)}
    assert labels["Договор"] == "не заключён" and labels["Цены"] == "с НДС"
    assert labels["Коммерческое предложение"] == "КП П-17/2"
    assert _merges(exported.content) == [f"A{n}:B{n}" for n in range(2, 14)]
    assert labels["БИН/ИИН"] == "040140000385" and labels["Дата"] == "23.12.2026"
    assert [cells[f"{col}15"] for col in "ABCDEFGH"] == [
        "№",
        "Услуга",
        "Период",
        "Ед.",
        "Количество",
        "Цена",
        "Скидка",
        "Сумма",
    ]
    assert cells["C16"] == "20.12.2026–23.12.2026" and cells["C17"] == ""
    assert (cells["B18"], cells["H18"]) == ("Итого", Decimal("815000.00"))
    assert not list(_sheet_xml(exported.content).iter(f"{_MAIN}f"))


async def test_xlsx_sale_lines_layout() -> None:
    exported = await OneCXlsxAccountingAdapter().export_sale_lines(sale_lines())

    cells = read_cells(exported.content)
    assert cells["A1"] == "Строки для акта"
    assert _merges(exported.content) == [f"A{n}:B{n}" for n in range(2, 6)]
    assert {cells[f"A{n}"]: cells[f"C{n}"] for n in range(2, 6)} == {
        "Запрос": "П-17",
        "Дата": "24.12.2026",
        "Заказчик": "ТОО «Арман»",
        "Цены": "без НДС",
    }
    assert [cells[f"{col}7"] for col in "ABCDEFGH"] == [
        "№",
        "Гость",
        "Номер",
        "Заезд",
        "Выезд",
        "Ночей",
        "Цена за ночь",
        "Сумма",
    ]
    assert [cells[f"{col}9"] for col in "BCDEF"] == ["", "514", "21.12.2026", "23.12.2026", 2]
    assert (cells["B10"], cells["H10"]) == ("Итого", Decimal("125000.00"))


# --- Fake: одна «1С» --------------------------------------------------------------


async def test_fake_keeps_files_and_one_card_for_payer_and_guest() -> None:
    """Плательщик продаж и гость «Документов для АВР» с тем же БИН — одна карточка «1С»."""
    fake = FakeAccountingAdapter()
    period = {"period_from": date(2026, 12, 1), "period_to": date(2026, 12, 23)}
    payer_row = CounterpartyRow.model_validate(PAYER.model_dump())

    await fake.export_counterparties([payer_row], **period)
    await fake.export_invoice_request(invoice())
    await fake.export_sale_lines(sale_lines())

    assert fake.counterparties == {PAYER.bin_iin: PAYER}
    assert fake.invoices == [invoice()] and fake.sale_lines == [sale_lines()]
