"""Контракт `AccountingPort.read_expenses` — оплаты поставщикам из выгрузки (R-7, ADR-007,
spec 0093 §7; ADR-029 §1 «снимок внутрь»).

Канон — `tests/test_accounting_port_employees.py`: один набор на ВСЕ адаптеры; файл адаптер
«пишет» сам — в своём формате (`write_file`), а `broken_file` — его файл, где в строке 3 у
документа 777 сумма не число. Ниже контракта — раскладка выгрузки 1С адаптера `onec_xlsx`:
заголовок под названием отчёта, суммы с пробелами и запятой, XLSX через песочницу, чужие
колонки не читаются.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest

from hospitality.integrations.accounting import FakeAccountingAdapter, OneCXlsxAccountingAdapter
from hospitality.integrations.accounting.expenses_table import parse_amount, parse_day
from hospitality.shared.ports.accounting.budgets import ExpenseRecord
from hospitality.shared.ports.accounting.core import AccountingFileError, AccountingFileProblem
from hospitality.shared.ports.accounting.port import AccountingPort
from hospitality.shared.xlsx import build_xlsx


@dataclass(frozen=True)
class Source:
    port: AccountingPort
    write_file: Callable[[Sequence[ExpenseRecord]], bytes]
    broken_file: bytes


def _fake_file(records: Sequence[ExpenseRecord]) -> bytes:
    lines = ["external_id,paid_on,amount,counterparty,purpose,department,article"] + [
        f"{r.external_id},{r.paid_on.isoformat()},{r.amount},{r.counterparty},{r.purpose},"
        f"{r.department},{r.article}"
        for r in records
    ]
    return "\n".join(lines).encode()


def _fake() -> Source:
    return Source(
        port=FakeAccountingAdapter(),
        write_file=_fake_file,
        broken_file=(
            "external_id,paid_on,amount,counterparty,purpose\n"
            "001,2027-01-10,100.00,ТОО Чистота,СЗ-2027/1\n"
            "777,2027-01-11,сто,ТОО Чистота,СЗ-2027/2\n"
        ).encode(),
    )


def _onec_file(records: Sequence[ExpenseRecord]) -> bytes:
    """Выгрузка, как из журнала «Списание с расчётного счёта»: свои колонки, лишние — рядом."""
    lines = ["Дата;Номер;Сумма;Контрагент;Назначение платежа;Подразделение;Статья ДДС;Валюта"]
    lines += [
        f"{r.paid_on:%d.%m.%Y};{r.external_id};{r.amount};{r.counterparty};{r.purpose};"
        f"{r.department};{r.article};KZT"
        for r in records
    ]
    return "\r\n".join(lines).encode("utf-8-sig")


def _onec() -> Source:
    return Source(
        port=OneCXlsxAccountingAdapter(),
        write_file=_onec_file,
        broken_file="Номер;Дата;Сумма\n001;10.01.2027;100\n777;11.01.2027;сто\n".encode(),
    )


ADAPTERS: dict[str, Callable[[], Source]] = {"fake": _fake, "onec_xlsx": _onec}


@pytest.fixture(params=sorted(ADAPTERS))
def source(request: pytest.FixtureRequest) -> Source:
    return ADAPTERS[request.param]()


async def test_expenses_round_trip_in_file_order(source: Source) -> None:
    """Номер с ведущими нулями цел; минус — возврат; пустые подразделение и статья — пусто."""
    records = (
        ExpenseRecord(
            line=2,
            external_id="00014",
            paid_on=date(2027, 1, 10),
            amount=Decimal("125000.50"),
            counterparty="ТОО Чистота",
            purpose="Оплата по СЗ-2027/14 за моющие средства",
            department="Хозяйственная служба",
            article="Расходные материалы",
        ),
        ExpenseRecord(
            line=3,
            external_id="00015",
            paid_on=date(2027, 1, 11),
            amount=Decimal("-300.00"),
            counterparty="ИП Ахметов",
            purpose="Возврат",
        ),
    )
    snapshot = await source.port.read_expenses(source.write_file(records))
    assert snapshot.rows == records


async def test_row_without_number_is_skipped(source: Source) -> None:
    record = ExpenseRecord(
        line=2, external_id="001", paid_on=date(2027, 1, 10), amount=Decimal("10.00")
    )
    with_total = source.write_file([record]) + "\n,,10.00,Итого,,,".encode()
    snapshot = await source.port.read_expenses(with_total)
    assert [row.external_id for row in snapshot.rows] == ["001"]


async def test_bad_amount_is_named_without_its_content(source: Source) -> None:
    with pytest.raises(AccountingFileError) as error:
        await source.port.read_expenses(source.broken_file)
    assert (error.value.line, error.value.problem) == (3, AccountingFileProblem.VALUE)
    assert "777" not in str(error.value)


async def test_empty_file_is_rejected(source: Source) -> None:
    with pytest.raises(AccountingFileError):
        await source.port.read_expenses(b"")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1 234,50", Decimal("1234.50")),
        ("1\u00a0234,5", Decimal("1234.50")),
        ("1,234.56", Decimal("1234.56")),
        ("1.234,56", Decimal("1234.56")),
        ("1234.5", Decimal("1234.50")),
        ("-300", Decimal("-300.00")),
        ("0", None),
        ("0,001", None),
        ("сто", None),
        ("NaN", None),
        ("1000000000000", None),
        ("1e30", None),
    ],
)
def test_amount_cells(text: str, expected: Decimal | None) -> None:
    assert parse_amount(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("25.12.2026", date(2026, 12, 25)),
        ("5.1.2027 0:00:00", date(2027, 1, 5)),
        ("2026-12-25", date(2026, 12, 25)),
        ("2026-12-25T00:00:00", date(2026, 12, 25)),
        ("31.02.2027", None),
        ("вчера", None),
        ("", None),
    ],
)
def test_day_cells(text: str, expected: date | None) -> None:
    assert parse_day(text) == expected


# --- Раскладка выгрузки 1С (`onec_xlsx`) ------------------------------------------


async def test_onec_header_below_report_title_without_department_columns() -> None:
    content = (
        "Списание с расчетного счета\nОрганизация: пилотный отель\n\n"
        "Дата;Номер;Сумма документа;Получатель;Назначение;БИН получателя\n"
        "10.01.2027 0:00:00;00014;125 000,50;ТОО Чистота;По СЗ-2027/14;123456789012\n"
    ).encode()
    snapshot = await OneCXlsxAccountingAdapter().read_expenses(content)
    assert snapshot.rows == (
        ExpenseRecord(
            line=5,
            external_id="00014",
            paid_on=date(2027, 1, 10),
            amount=Decimal("125000.50"),
            counterparty="ТОО Чистота",
            purpose="По СЗ-2027/14",
        ),
    )
    assert "123456789012" not in repr(snapshot)


async def test_onec_reads_xlsx_through_the_sandbox() -> None:
    workbook = build_xlsx(
        "Оплаты",
        [
            ["Номер документа", "Дата платежа", "Сумма", "Контрагент", "Статья затрат"],
            ["00014", "2027-01-10", "125000.5", "ТОО Чистота", "Расходные материалы"],
        ],
        widths=(16, 14, 14, 30, 24),
    )
    snapshot = await OneCXlsxAccountingAdapter().read_expenses(workbook)
    assert snapshot.rows == (
        ExpenseRecord(
            line=2,
            external_id="00014",
            paid_on=date(2027, 1, 10),
            amount=Decimal("125000.50"),
            counterparty="ТОО Чистота",
            article="Расходные материалы",
        ),
    )


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("Номер;Контрагент\n001;ТОО\n".encode(), AccountingFileProblem.COLUMNS),
        (b"\xd0\xcf\x11\xe0 old xls", AccountingFileProblem.FORMAT),
    ],
)
async def test_onec_file_without_columns_or_old_format(
    content: bytes, problem: AccountingFileProblem
) -> None:
    with pytest.raises(AccountingFileError) as error:
        await OneCXlsxAccountingAdapter().read_expenses(content)
    assert (error.value.problem, error.value.line) == (problem, None)
