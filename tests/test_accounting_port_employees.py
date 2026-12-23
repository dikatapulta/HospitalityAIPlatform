"""Контракт `AccountingPort.read_employees` — список работников из выгрузки (R-7, ADR-007,
spec 0096 §7; ADR-029 §1 «снимок внутрь»).

Канон — `tests/test_time_clock_port.py`: один набор на ВСЕ адаптеры; файл адаптер умеет
«написать» сам — в своём формате (`write_file`), а `broken_file` — его файл, где в строке 3
табельный номер 999999 без ФИО. Ниже контракта — раскладка выгрузки 1С адаптера `onec_xlsx`:
заголовок под названием отчёта, «Таб. №» и «Ф.И.О.», ФИО тремя колонками, группы
и повтор заголовка, XLSX через песочницу, чужие колонки не читаются.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import pytest

from hospitality.integrations.accounting import FakeAccountingAdapter, OneCXlsxAccountingAdapter
from hospitality.integrations.accounting.xlsx import build_xlsx
from hospitality.shared.ports.accounting.core import AccountingFileError, AccountingFileProblem
from hospitality.shared.ports.accounting.port import AccountingPort
from hospitality.shared.ports.accounting.timesheet import EmployeeRecord


@dataclass(frozen=True)
class Source:
    port: AccountingPort
    write_file: Callable[[Sequence[EmployeeRecord]], bytes]
    broken_file: bytes


def _fake_file(records: Sequence[EmployeeRecord]) -> bytes:
    lines = ["personnel_number,full_name,position,department"] + [
        f"{r.personnel_number},{r.full_name},{r.position},{r.department}" for r in records
    ]
    return "\n".join(lines).encode()


def _fake() -> Source:
    return Source(
        port=FakeAccountingAdapter(),
        write_file=_fake_file,
        broken_file=(
            "personnel_number,full_name,position,department\n"
            "00012,Айгерим Сериккызы,,\n"
            "999999,,Повар,\n"
        ).encode(),
    )


def _onec_file(records: Sequence[EmployeeRecord]) -> bytes:
    """Выгрузка, как из списка сотрудников 1С: колонки в своём порядке, лишние — рядом."""
    lines = ["Сотрудник;Табельный номер;Подразделение;Должность;Дата приема"]
    lines += [
        f"{r.full_name};{r.personnel_number};{r.department};{r.position};01.03.2025"
        for r in records
    ]
    return "\r\n".join(lines).encode("utf-8-sig")


def _onec() -> Source:
    return Source(
        port=OneCXlsxAccountingAdapter(),
        write_file=_onec_file,
        broken_file="ФИО;Табельный номер\nАйгерим;00012\n;999999\n".encode(),
    )


ADAPTERS: dict[str, Callable[[], Source]] = {"fake": _fake, "onec_xlsx": _onec}


@pytest.fixture(params=sorted(ADAPTERS))
def source(request: pytest.FixtureRequest) -> Source:
    return ADAPTERS[request.param]()


async def test_employees_round_trip_in_file_order(source: Source) -> None:
    """Табельный номер с ведущими нулями цел; пустая должность и подразделение — пусто."""
    records = (
        EmployeeRecord(
            line=2,
            personnel_number="0000-00012",
            full_name="Айгерим Сериккызы",
            position="Горничная",
            department="Хозяйственная служба",
        ),
        EmployeeRecord(line=3, personnel_number="00007", full_name="Данияр Ахметов"),
    )
    assert await source.port.read_employees(source.write_file(records)) == records


async def test_row_without_number_is_skipped(source: Source) -> None:
    content = source.write_file(
        [EmployeeRecord(line=2, personnel_number="00012", full_name="Айгерим")]
    )
    with_group = content + "\n,Итого: 1,,".encode()
    read = await source.port.read_employees(with_group)
    assert [record.personnel_number for record in read] == ["00012"]


async def test_number_without_name_is_named_without_its_content(source: Source) -> None:
    with pytest.raises(AccountingFileError) as error:
        await source.port.read_employees(source.broken_file)
    assert (error.value.line, error.value.problem) == (3, AccountingFileProblem.VALUE)
    assert "999999" not in str(error.value)


async def test_empty_file_is_rejected(source: Source) -> None:
    with pytest.raises(AccountingFileError):
        await source.port.read_employees(b"")


# --- Раскладка выгрузки 1С (`onec_xlsx`) ------------------------------------------


async def test_onec_header_below_report_title_and_short_names() -> None:
    content = (
        "Список сотрудников\nОрганизация: пилотный отель\n\n"
        "№;Таб. №;Ф.И.О.;Должность;ИИН\n"
        "1;00012;Айгерим  Сериккызы;Горничная;900101400123\n"
    ).encode()
    read = await OneCXlsxAccountingAdapter().read_employees(content)
    assert read == (
        EmployeeRecord(
            line=5, personnel_number="00012", full_name="Айгерим Сериккызы", position="Горничная"
        ),
    )
    assert "900101400123" not in repr(read)


async def test_onec_name_in_three_columns_groups_and_repeated_header() -> None:
    content = (
        "Табельный номер;Фамилия;Имя;Отчество;Подразделение\n"
        ";Ресторан;;;\n"
        "00031;Ахметов;Данияр;;Ресторан\n"
        "Табельный номер;Фамилия;Имя;Отчество;Подразделение\n"
        "00032;Сериккызы;Айгерим;Болатовна;Ресторан\n"
    ).encode()
    read = await OneCXlsxAccountingAdapter().read_employees(content)
    assert [(r.line, r.personnel_number, r.full_name) for r in read] == [
        (3, "00031", "Ахметов Данияр"),
        (5, "00032", "Сериккызы Айгерим Болатовна"),
    ]


async def test_onec_reads_xlsx_through_the_sandbox() -> None:
    workbook = build_xlsx(
        "Сотрудники",
        [
            ["Табельный номер", "ФИО", "Должность", "Подразделение"],
            ["0000-00012", "Айгерим Сериккызы", "Горничная", "Хозяйственная служба"],
        ],
        widths=(16, 30, 20, 24),
    )
    read = await OneCXlsxAccountingAdapter().read_employees(workbook)
    assert read == (
        EmployeeRecord(
            line=2,
            personnel_number="0000-00012",
            full_name="Айгерим Сериккызы",
            position="Горничная",
            department="Хозяйственная служба",
        ),
    )


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("ФИО;Должность\nАйгерим;Горничная\n".encode(), AccountingFileProblem.COLUMNS),
        (b"\xd0\xcf\x11\xe0 old xls", AccountingFileProblem.FORMAT),
    ],
)
async def test_onec_file_without_columns_or_old_format(
    content: bytes, problem: AccountingFileProblem
) -> None:
    with pytest.raises(AccountingFileError) as error:
        await OneCXlsxAccountingAdapter().read_employees(content)
    assert (error.value.problem, error.value.line) == (problem, None)
